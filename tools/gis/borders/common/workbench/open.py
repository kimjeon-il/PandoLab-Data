import ctypes, subprocess, sys, time, urllib.request, webbrowser
from pathlib import Path

url='http://127.0.0.1:8779/'

def running(address):
    try:
        with urllib.request.urlopen(address+'head',timeout=1) as res:
            return b'"workbench"' in res.read(2048)
    except OSError:
        return False

if not running(url):
    p=subprocess.Popen([sys.executable,'-B',str(Path(__file__).with_name('review.py'))],
                       creationflags=subprocess.CREATE_NO_WINDOW)
    for i in range(45):
        time.sleep(.25)
        if running(url):break
        if p.poll() is not None:break
if running(url):
    webbrowser.open(url)
else:
    ctypes.windll.user32.MessageBoxW(0,'현대 기준 데이터와 8779 포트, 로컬 라이브러리를 확인하세요.','PandoLab · 실행 실패',16)
