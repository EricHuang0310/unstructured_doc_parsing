"""
執行外部程式（LibreOffice、7z）並在逾時時連同其子程序一起結束

subprocess.run(timeout=…) 只會結束直接啟動的程序；LibreOffice 的 soffice 會再啟動 soffice.bin，
逾時後 soffice.bin 可能殘留在背景佔用資源。這裡讓外部程式在獨立的程序群組執行，逾時就整組結束。
Linux：程序群組＋SIGKILL；Windows（2026-11-27 起本機開發）：沒有程序群組訊號，改用 taskkill /T 結束整棵程序樹。
"""
import os
import signal
import subprocess


# 在工作子程序裡執行時，job_runner 會設定這個環境變數：外部程式的程序群組編號記到該檔，
# 工作被強制中止時，job_manager 依此把 LibreOffice / 7z 一併結束（它們在獨立的程序群組，不會跟著子程序被結束）
PGID_FILE_ENV = "PARSE_PGID_FILE"


class ExternalTimeout(RuntimeError):
    pass


def new_group() -> dict:
    """Popen 參數：外部程式在獨立的程序群組執行（結束時才能整組結束、不影響呼叫端）"""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def kill_tree(pid: int) -> None:
    """強制結束 pid 與它啟動的所有程序。Linux：pid 是程序群組編號（new_group / setsid 建立）；Windows：依父子關係"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], capture_output=True, timeout=30)
        else:
            os.killpg(int(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, ValueError, TypeError, OSError, subprocess.TimeoutExpired):
        pass


def run_killable(cmd: list[str], timeout: float, name: str = "", text: bool = False) -> subprocess.CompletedProcess:
    """執行 cmd；逾時則結束整個程序群組並拋出 ExternalTimeout（訊息可直接顯示給使用者）"""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                         text=text, errors="replace" if text else None, **new_group())
    pgid_file = os.environ.get(PGID_FILE_ENV)
    if pgid_file:
        try:
            with open(pgid_file, "a") as f:
                f.write(f"{p.pid}\n")
        except OSError:
            pass
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(p.pid)
        p.communicate()
        raise ExternalTimeout(f"{name or os.path.basename(cmd[0])} 執行超過 {timeout:.0f} 秒，已中止")
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)
