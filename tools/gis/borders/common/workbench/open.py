import ctypes, subprocess, sys, time, webbrowser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workbench import endpoint


def ensure_running():
    if endpoint.running():
        return True
    p=subprocess.Popen([sys.executable,'-B',str(Path(__file__).with_name('review.py'))],
                       creationflags=subprocess.CREATE_NO_WINDOW)
    for _ in range(45):
        time.sleep(.25)
        if endpoint.running():
            return True
        if p.poll() is not None:
            break
    return False


if __name__ == '__main__':
    if ensure_running():
        webbrowser.open(endpoint.ORIGIN + '/')
    else:
        ctypes.windll.user32.MessageBoxW(0,f'검수기를 열 수 없습니다. {endpoint.ORIGIN} 주소와 로컬 라이브러리를 확인하세요.','PandoLab · 실행 실패',16)
