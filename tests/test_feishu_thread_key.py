from pathlib import Path
import sys


def test_thread_keys(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "feishu-daily-agent"))
    from app.feishu.messages import thread_key
    assert thread_key("c", "t", "r", "m") == "c:t"
    assert thread_key("c", "", "r", "m") == "c:r"
    assert thread_key("c", "", "", "m") == "c:m"
    assert {thread_key("c", "", "m", str(i)) for i in range(3)} == {"c:m"}
