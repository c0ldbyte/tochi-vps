#!/usr/bin/env python3
"""Small, single-team Linear client for the bridge, journal and T3 agents."""
import argparse
import http.client
import json
import os
import re
import stat
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = Path.home() / '.config/tochi/linear.json'
KEY = ROOT / '.private/linear_key'
NEEDS_OWNER = {'needs owner', 'in review', 'waiting for approval', 'нужна проверка', 'на проверке', 'ждёт решения'}
FIELDS = 'id identifier title url description updatedAt team { id key } state { id name type }'
META = """query($key:String!){
  viewer { organization { urlKey } }
  teams(filter:{key:{eq:$key}}) {
    nodes { id key states { nodes { id name type position } } }
  }
}"""


class LinearError(RuntimeError):
    """Messages never include request bodies, credentials, or server response text."""


def settings():
    if not CONFIG.is_file() or not KEY.is_file():
        return None
    try:
        cfg = json.loads(CONFIG.read_text())
        team, workspace, mode = cfg['team'].strip().upper(), cfg['workspace'].strip().lower(), cfg['mode']
        if mode == 'off':
            return None
        if not (re.fullmatch(r'[A-Z0-9]{1,32}', team) and re.fullmatch(r'[a-z0-9_-]{1,100}', workspace)
                and mode in ('read', 'manage')):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise LinearError('Проверьте team, workspace и mode в linear.json.') from None
    return {'team': team, 'workspace': workspace, 'mode': mode}


def enabled(write=False):
    cfg = settings()
    return bool(cfg and (not write or cfg['mode'] == 'manage'))


def transport(document, variables):
    meta = KEY.lstat()
    if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_mode & 0o077:
        raise LinearError('Файл linear_key должен принадлежать пользователю службы и иметь права 0600.')
    key = KEY.read_text().strip()
    if not key or any(c.isspace() for c in key):
        raise LinearError('Проверьте персональный API-ключ Linear.')
    payload = json.dumps({'query': document, 'variables': variables}).encode()
    with closing(http.client.HTTPSConnection('api.linear.app', timeout=18)) as conn:
        conn.request('POST', '/graphql', payload, {'Authorization': key, 'Content-Type': 'application/json'})
        reply = conn.getresponse()
        if reply.status != 200:
            raise LinearError(f'Linear вернул HTTP {reply.status}.')
        data = json.loads(reply.read())
    if data.get('errors'):
        if any('entity not found' in str(err.get('message', '')).lower() for err in data['errors']):
            raise LookupError('Linear entity not found')
        raise LinearError('Linear отклонил запрос. Проверьте права и параметры.')
    return data['data']


class Client:
    """All issue operations are scoped to the configured workspace and team."""

    def __init__(self, cfg, request=None):
        self.cfg, self._request = cfg, request or transport
        self._uses_local_key = request is None
        self._team = None

    @property
    def team(self):
        if self._team is None:
            data = self._request(META, {'key': self.cfg['team']})
            teams = data['teams']['nodes']
            if (data['viewer']['organization']['urlKey'].lower() != self.cfg['workspace']
                    or len(teams) != 1 or teams[0]['key'] != self.cfg['team']):
                raise LinearError('Linear вернул другое пространство или команду.')
            self._team = teams[0]
        return self._team

    def writable(self):
        if self._uses_local_key and settings() != self.cfg:
            raise LinearError('Настройки Linear изменились. Повторите запрос.')
        if self.cfg['mode'] != 'manage':
            raise LinearError('Linear подключён в режиме read. Запись отключена.')

    def _mutate(self, operation, document, variables):
        self.writable()
        self.team  # Check workspace before the first write.
        result = self._request(document, variables)[operation]
        if not result.get('success'):
            raise LinearError('Linear не подтвердил запись.')
        return result

    def state_id(self, name=None, *, kind=None):
        states = sorted(self.team['states']['nodes'], key=lambda s: s.get('position', 0))
        for state in states:
            if (name and state['name'].casefold() == name.casefold()) or (kind and state['type'] == kind):
                return state['id']
        raise LinearError('Не найден статус команды. Посмотрите доступные названия через --states.')

    def _check_issue(self, issue):
        if (not issue or issue['team']['id'] != self.team['id']
                or issue['team']['key'] != self.cfg['team']):
            raise LinearError('Задача недоступна в выбранной команде.')
        return issue

    def issue(self, identifier, *, internal=False):
        if not internal and not re.fullmatch(re.escape(self.cfg['team']) + r'-[1-9][0-9]*', identifier):
            raise LinearError('Укажите номер задачи своей команды.')
        self.team
        data = self._request('query($id:String!){issue(id:$id){' + FIELDS + '}}', {'id': identifier})
        return self._check_issue(data['issue'])

    def issues(self, *, since=None, label=None, marker=None, needs_owner=False):
        filters = {'team': {'id': {'eq': self.team['id']}}}
        if marker is None:
            filters['state'] = {'type': {'nin': ['completed', 'canceled']}}
        else:
            filters['description'] = {'contains': marker}
        if since:
            filters['updatedAt'] = {'gte': since}
        if label:
            filters['labels'] = {'name': {'eq': label}}
        items, cursor = [], None
        for _ in range(10):
            result = self._request(
                'query($after:String,$filter:IssueFilter!){issues(first:100,after:$after,filter:$filter,'
                'orderBy:updatedAt){nodes{' + FIELDS + '}pageInfo{hasNextPage endCursor}}}',
                {'after': cursor, 'filter': filters})['issues']
            for issue in result['nodes']:
                self._check_issue(issue)
                if not needs_owner or issue['state']['name'].casefold() in NEEDS_OWNER:
                    items.append(issue)
            if not result['pageInfo']['hasNextPage']:
                return items
            cursor = result['pageInfo']['endCursor']
        raise LinearError('Слишком много задач для полной сводки. Сократите период.')

    def label(self, name):
        self.writable()
        team_id = self.team['id']
        labels = self._request('query($name:String!){issueLabels(filter:{name:{eq:$name}})'
                               '{nodes{id team{id}}}}', {'name': name})['issueLabels']['nodes']
        for label in labels:
            if not label['team'] or label['team']['id'] == team_id:
                return label['id']
        made = self._mutate('issueLabelCreate',
                            'mutation($input:IssueLabelCreateInput!){issueLabelCreate(input:$input)'
                            '{success issueLabel{id}}}',
                            {'input': {'name': name, 'teamId': team_id, 'color': '#95a2b3'}})
        return made['issueLabel']['id']

    def create(self, title, description='', state_id=None, label=None):
        self.writable()
        if not title.strip():
            raise LinearError('Нужен заголовок задачи.')
        fields = {'teamId': self.team['id'], 'title': title, 'description': description}
        if state_id:
            fields['stateId'] = state_id
        if label:
            fields['labelIds'] = [label]
        made = self._mutate('issueCreate',
                            'mutation($input:IssueCreateInput!){issueCreate(input:$input)'
                            '{success issue{id identifier title url team{id key}}}}', {'input': fields})
        return self._check_issue(made['issue'])

    def update(self, issue_id, fields):
        self.writable()
        self.issue(issue_id, internal=True)
        if set(fields) not in ({'stateId'}, {'description'}):
            raise LinearError('Допустимо изменить только статус или описание.')
        return self._mutate('issueUpdate',
                            'mutation($id:String!,$input:IssueUpdateInput!){issueUpdate(id:$id,input:$input){success}}',
                            {'id': issue_id, 'input': fields})

    def comment(self, issue_id, body):
        self.writable()
        self.issue(issue_id, internal=True)
        if not body.strip():
            raise LinearError('Нужен текст комментария.')
        return self._mutate('commentCreate',
                            'mutation($input:CommentCreateInput!){commentCreate(input:$input){success}}',
                            {'input': {'issueId': issue_id, 'body': body}})


def client():
    cfg = settings()
    return Client(cfg) if cfg else None


def open_issues(since=None, *, needs_owner=False, label=None):
    api = client()
    return api.issues(since=since, needs_owner=needs_owner, label=label) if api else []


def run(args):
    api = client()
    if not api:
        if args.open or args.needs_owner or args.states:
            return []
        if args.check or args.show:
            return {'enabled': False}
        raise LinearError('Linear не подключён. Изменений нет.')
    if args.check:
        api.team
        return {'enabled': True, **api.cfg}
    if args.states:
        return [s['name'] for s in api.team['states']['nodes']]
    if args.open or args.needs_owner:
        rows = api.issues(needs_owner=args.needs_owner)
        return [{k: row[k] for k in ('identifier', 'title', 'url', 'updatedAt', 'state')} for row in rows]
    if args.show:
        return api.issue(args.show.upper())
    api.writable()
    if args.create is not None:
        state = api.state_id(args.state) if args.state else None
        return api.create(args.create, args.description or '', state)
    identifier, value = args.comment or args.move
    issue = api.issue(identifier.upper())
    if args.comment:
        return api.comment(issue['id'], value)
    return api.update(issue['id'], {'stateId': api.state_id(value)})


def main(argv=None):
    parser = argparse.ArgumentParser(description='Задачи одной команды Linear. Режим read или manage.')
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--check', action='store_true', help='проверить команду и пространство')
    action.add_argument('--open', action='store_true', help='открытые задачи')
    action.add_argument('--needs-owner', action='store_true', help='нужна проверка или решение')
    action.add_argument('--states', action='store_true', help='названия статусов команды')
    action.add_argument('--show', metavar='TASK')
    action.add_argument('--create', metavar='TITLE')
    action.add_argument('--comment', nargs=2, metavar=('TASK', 'TEXT'))
    action.add_argument('--move', nargs=2, metavar=('TASK', 'STATE'))
    parser.add_argument('--description', help='описание новой задачи')
    parser.add_argument('--state', help='статус новой задачи')
    args = parser.parse_args(argv)
    if args.create is None and (args.description is not None or args.state is not None):
        parser.error('--description и --state применяются только с --create')
    try:
        print(json.dumps(run(args), ensure_ascii=False))
    except LinearError as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception as error:
        print(f'Linear: {type(error).__name__}. Проверьте подключение и статус задачи.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
