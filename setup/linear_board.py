"""Configure one personal Linear team for either installation. No mutation during setup."""
import getpass
import http.client
import json
import re
import subprocess
import sys

SOURCE = "git:https://github.com/vburojevic/bb-plugin-linear.git@6c32d00d3730faf840866fc620cedadb48aac8f3"
START = "<!-- tochi-linear:start -->"
END = "<!-- tochi-linear:end -->"


class BoardError(Exception):
    pass


def discover(token):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{15,200}", token):
        raise BoardError("Проверьте персональный ключ Linear.")
    query = """query TochiSetup($after: String) {
        viewer { organization { urlKey } }
        teams(first: 50, after: $after) {
            nodes { key name }
            pageInfo { hasNextPage endCursor }
        }
    }"""
    conn = http.client.HTTPSConnection("api.linear.app", timeout=20)
    cursor, teams = None, {}
    try:
        for _ in range(20):
            payload = json.dumps({"query": query, "variables": {"after": cursor}}).encode()
            conn.request("POST", "/graphql", payload, {"Authorization": token, "Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise BoardError("Linear отклонил запрос. Проверьте ключ и доступ к команде.")
            reply = json.loads(response.read())
            if reply.get("errors"):
                raise BoardError("Не удалось прочитать команды. Проверьте доступ API в Linear.")
            data = reply["data"]
            workspace = data["viewer"]["organization"]["urlKey"]
            for row in data["teams"]["nodes"]:
                if re.fullmatch(r"[A-Za-z0-9]{1,32}", row["key"]):
                    teams[row["key"]] = "".join(ch for ch in row["name"] if ch.isprintable())[:80]
            page = data["teams"]["pageInfo"]
            if not page["hasNextPage"]:
                break
            cursor = page["endCursor"]
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError):
        raise BoardError("Не удалось получить список команд из Linear.") from None
    finally:
        conn.close()
    if not teams or not re.fullmatch(r"[A-Za-z0-9_-]+", workspace):
        raise BoardError("У ключа нет доступной команды Linear.")
    return workspace, teams


def prepare(w):
    plugins = w.plugins()
    if "linear" not in plugins:
        print("Устанавливаю плагин Linear для BB…", flush=True)
        w.bb("plugin", "install", "--yes", SOURCE)
    elif plugins["linear"].get("source") != SOURCE or plugins["linear"].get("version") != "0.8.1":
        raise BoardError("Обнаружен другой плагин Linear. Его состояние не изменено.")
    elif not plugins["linear"]["enabled"]:
        w.bb("plugin", "enable", "linear")
    plugin = w.plugins().get("linear", {})
    if plugin.get("source") != SOURCE or plugin.get("version") != "0.8.1":
        raise BoardError("Установлен другой плагин Linear. Его ключ и настройки не изменены.")
    cfg = json.loads(w.bb("plugin", "config", "linear", "--json"))["values"]
    if any(cfg.get(f"apiKey{i}", {}).get("set") for i in (2, 3, 4)):
        raise BoardError("В BB уже есть другие рабочие пространства. Автоматическая настройка остановлена.")
    return cfg


def profiles(w, engine):
    return ([w.HOME / "tochi-workspace/AGENTS.md", w.HOME / "tg-chief/tochi-role.md"] if engine == "t3" else
             [w.AGENTS / slug / "IDENTITY.md" for slug in ("tochi", *w.ROLES)])


def update_prompts(w, engine, config):
    paths = profiles(w, engine)
    block = ""
    if config:
        rules = (w.ROOT / "prompts/linear.md").read_text()
        commands = (w.ROOT / f"prompts/linear-{engine}.md").read_text()
        block = START + "\n" + rules + "\n" + commands + END + "\n"
        for key, value in config.items():
            block = block.replace("{{" + key + "}}", value)
    for path in paths:
        if not path.exists():
            continue
        content = path.read_text()
        if START in content and END in content:
            content = re.sub(re.escape(START) + ".*?" + re.escape(END), "", content, flags=re.S)
        w.write(path, content.rstrip() + "\n" + ("\n" + block if block else ""))
    if engine == "bb":
        w.bb("plugin", "reload", "agents")


def connect(w, engine, mode, token, team, workspace):
    if mode not in ("read", "manage"):
        raise BoardError("Выберите режим read или manage.")
    config = dict(team=team, workspace=workspace, mode=mode)
    config_file = w.CONF / "linear.json"
    if config_file.exists():
        old = json.loads(config_file.read_text())
        if old["workspace"] != workspace or old["team"] != team:
            raise BoardError("Этот профиль уже привязан к другой команде. Для другого владельца нужна чистая установка.")
    if engine == "bb":
        cfg = prepare(w)
        keyfile = w.HOME / ".bb/plugins/linear/secrets/apiKey"
        if cfg.get("apiKey", {}).get("set") and not config_file.exists():
            raise BoardError("В BB уже есть независимая настройка Linear. Ключ не заменён.")
        projects = json.loads(w.bb("project", "list", "--include-personal", "--json"))
        project = next((p["id"] for p in projects if p["kind"] == "personal"), None)
        if not project or not re.fullmatch(r"[a-zA-Z0-9_-]+", project):
            raise BoardError("Не найден личный проект BB.")
        config["project"] = project
        w.configure("linear", allowWrites=False, agentWrites="off", autoBind=False, spawnMovesStatus=False,
                    includeSubTeams=False, threadMovesStatus=False, prTransitions=False, linkBackComment=False)
    else:
        keyfile = w.PRIVATE / "linear_key"
    # BB 0.51.0 reads secret descriptors from <dataDir>/plugins/<id>/secrets/<key>.
    # The token never appears in CLI arguments, the profile or the prompt.
    previous = keyfile.read_text() if keyfile.exists() else None
    old_config = config_file.read_text() if config_file.exists() else None
    identities = {p: p.read_text() for p in profiles(w, engine) if p.exists()}
    try:
        w.write(keyfile, token)
        if engine == "bb":
            w.bb("plugin", "reload", "linear")
            w.bb("linear", "refresh")
            items = json.loads(w.bb("linear", "teams", "--json"))["teams"]
            if sum(row["key"] == team for row in items) != 1:
                raise BoardError("Команда не найдена однозначно. Права на запись выключены.")
            role = "primary" if mode == "manage" else "read"
            w.bb("linear", "bind", team, "--project", project, "--role", role)
            w.bb("linear", "sync")
            w.bb("linear", "issues", "--project", project, "--team", team, "--limit", "1", "--json")
        update_prompts(w, engine, config)
        w.write(config_file, json.dumps(config, ensure_ascii=False))
        if engine == "bb" and mode == "manage":
            w.configure("linear", agentWrites="full", allowWrites=True)
    except BaseException:
        if previous is None:
            keyfile.unlink(missing_ok=True)
        else:
            w.write(keyfile, previous)
        if old_config is None:
            config_file.unlink(missing_ok=True)
        else:
            w.write(config_file, old_config)
        for path, content in identities.items():
            if not path.exists() or path.read_text() != content:
                w.write(path, content)
        if engine == "bb":
            # A failed upgrade must never leave newly enabled write access.
            w.configure("linear", allowWrites=False, agentWrites="off")
            w.bb("plugin", "reload", "linear")
            w.bb("plugin", "reload", "agents")
        raise
    return config


def summary(w):
    path = w.CONF / "linear.json"
    if not path.exists():
        return "Linear отключён"
    cfg = json.loads(path.read_text())
    mode = {"manage": "ведение задач", "read": "только чтение", "off": "отключён"}[cfg["mode"]]
    return f"Linear · {cfg['workspace']} / {cfg['team']} · {mode}"


def run(w, engine, args):
    path = w.CONF / "linear.json"
    if args == ["status"]:
        print(summary(w))
        return
    if args == ["off"]:
        if path.exists():
            cfg = json.loads(path.read_text())
            if engine == "bb" and w.plugins().get("linear", {}).get("enabled"):
                w.configure("linear", allowWrites=False, agentWrites="off")
                w.bb("plugin", "disable", "linear")
            cfg["mode"] = "off"
            w.write(path, json.dumps(cfg))
            (w.PRIVATE / "linear_key" if engine == "t3" else
             w.HOME / ".bb/plugins/linear/secrets/apiKey").unlink(missing_ok=True)
            update_prompts(w, engine, None)
        print("Linear отключён. Локальная история сохранена.")
        return
    if args or not sys.stdin.isatty():
        raise BoardError("Запустите sudo tochi linear в интерактивном терминале.")
    print("Создайте личный ключ Linear для одной команды. В режиме ведения нужны права на изменения.")
    token = getpass.getpass("Linear API key (ввод скрыт): ").strip()
    workspace, teams = discover(token)
    print("Рабочее пространство", workspace)
    for key, name in teams.items():
        print(f"  {key} · {name}")
    default = next(iter(teams)) if len(teams) == 1 else ""
    chosen = input(f"Код команды [{default}]: ").strip() or default
    team = next((k for k in teams if k.casefold() == chosen.casefold()), None)
    if not team:
        raise BoardError("Выберите команду из списка.")
    print("1. Только чтение   2. Вести задачи, менять статусы и писать комментарии")
    if engine == "t3":
        print("В режиме 2 журнал T3 автоматически передаёт в Linear заголовок длинного поручения, "
              "статус, время и идентификатор ветки. Учитывайте, кто видит команду.")
    choice = input("Режим [1]: ").strip() or "1"
    if choice not in ("1", "2"):
        raise BoardError("Нужен режим 1 или 2.")
    connect(w, engine, "manage" if choice == "2" else "read", token, team, workspace)
    print(summary(w))
    print("Карточки при подключении не менялись. Право записи проверится при первом изменении.")


def offer(w, engine):
    if (w.CONF / "linear.json").exists():
        return
    if input("Подключить Linear для ведения задач? [д/Н] ").strip().lower() in {"д", "да", "y", "yes"}:
        try:
            run(w, engine, [])
        except (BoardError, w.SetupError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as err:
            if isinstance(err, (BoardError, w.SetupError)):
                print(err)
            print("Настройка Linear не закончена. Повторите через sudo tochi linear.")
