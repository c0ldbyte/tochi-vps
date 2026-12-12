"""Stub Bot API for a disposable, network-isolated service in the Ubuntu CI job."""
import time
from pathlib import Path

import bridge
import tglib


def request(method, data=None, *unused, **kwargs):
    if method == "getMe":
        result = {"id": 9, "username": "test_bot"}
    elif method == "getUpdates":
        if (data or {}).get("offset", 0) < 3:
            result = [{"update_id": uid, "message": {
                "message_id": uid, "text": "/start", "from": {"id": uid},
                "chat": {"id": uid, "type": "private"},
            }} for uid in (1, 2)]
        else:
            if (tglib.PRIVATE / "mock-reply").read_text() != "1":
                raise RuntimeError("Missing owner reply")
            (tglib.PRIVATE / "mock-ok").touch()
            time.sleep(1)
            result = []
    elif method == "sendMessage" and data["chat_id"] == 1:
        with (tglib.PRIVATE / "mock-reply").open("x") as target:
            target.write("1")
        result = {"message_id": 3, "chat": {"id": 1}}
    else:
        raise RuntimeError("Unexpected Telegram call")
    return {"ok": True, "result": result}


if __name__ == "__main__":
    if tglib.TOKEN != "0:test-token" or tglib.OWNER_ID != 1 or (Path.home() / ".config/tochi/profile.json").exists():
        raise SystemExit("Expected an empty test profile")
    tglib._raw_request = request
    bridge.main()
