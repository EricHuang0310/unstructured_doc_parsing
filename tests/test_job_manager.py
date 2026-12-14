"""工作管理：state.json 快取（2026-11-17：修改時間精度只有幾毫秒，讀到舊內容 → 誤判子程序異常結束）"""
import time

from service import job_manager as jm
from service.job_runner import write_json


def test_state_cache_sees_back_to_back_writes(tmp_path):
    """同一個毫秒內連續寫兩次（最後進度 → final），一定要讀到最新的"""
    m = jm.JobManager(tmp_path / "jobs")   # 獨立的工作資料夾，不碰執行中的服務
    jid = "t1"
    m.dir(jid).mkdir(parents=True)
    f = m.dir(jid) / "state.json"
    misses = 0
    for i in range(300):
        write_json(f, {"pages": [], "final": None, "i": i})
        assert m.state(jid)["i"] == i            # 先讀一次進快取
        write_json(f, {"pages": [], "final": {"status": "done"}, "i": i})
        misses += m.state(jid).get("final") is None
    assert misses == 0


def _hold_slot(directory, ready):
    from service.job_runner import FileSlots
    with FileSlots(directory, 1).slot():
        open(ready, "w").close()
        time.sleep(60)


def test_vlm_slot_released_when_holder_killed(tmp_path):
    """Gemma / OCR 並行名額：持有名額的工作被強制中止（SIGKILL）後名額要還回來
    （原本 BoundedSemaphore 會漏，93 次強制中止後所有工作卡在等名額）"""
    import multiprocessing
    import threading

    from service.job_runner import FileSlots
    slots = FileSlots(tmp_path / "slots", 1)
    ready = tmp_path / "ready"
    p = multiprocessing.get_context("spawn").Process(target=_hold_slot, args=(tmp_path / "slots", str(ready)))
    p.start()
    for _ in range(300):
        if ready.exists():
            break
        time.sleep(0.05)
    got = threading.Event()
    t = threading.Thread(target=lambda: (slots.slot().__enter__(), got.set()), daemon=True)
    t.start()
    assert not got.wait(0.5)                     # 被佔著：拿不到
    p.kill()   # Linux：SIGKILL；Windows：TerminateProcess（強制中止，不會跑任何清理）
    p.join()
    assert got.wait(5)                           # 持有者被殺 → 名額自動釋放


def test_vlm_slots_limit_threads(tmp_path):
    """同一程序內多個執行緒也受名額限制"""
    import threading

    from service.job_runner import FileSlots
    slots, lock, now, peak = FileSlots(tmp_path / "s", 2), threading.Lock(), [0], [0]

    def work():
        with slots.slot():
            with lock:
                now[0] += 1
                peak[0] = max(peak[0], now[0])
            time.sleep(0.1)
            with lock:
                now[0] -= 1
    ts = [threading.Thread(target=work) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert peak[0] == 2
