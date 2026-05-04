# videoaff2

Tool desktop Python (PySide6) để:
- phát hiện scene
- cắt + xáo trộn segment
- ghép video
- composite ảnh + overlap fade mask bằng **FFmpeg only**
- gắn lại audio

## Cài đặt

```bash
python -m venv .venv
.venv\\Scripts\\activate
pip install -r requirements.txt
```

Yêu cầu có `ffmpeg` và `ffprobe` trong PATH (hoặc đặt cạnh file `.exe` khi đóng gói).

## Chạy

```bash
python main.py
```

## Build portable .exe

```bash
pyinstaller --noconfirm --onedir --windowed main.py
```

Sau build, copy `ffmpeg.exe` và `ffprobe.exe` vào thư mục output của PyInstaller.
