import json
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from PySide6.QtCore import QSettings, Qt, QThread, Signal, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QProgressBar,
    QSlider,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from scenedetect import VideoManager, SceneManager
from scenedetect.detectors import ContentDetector

VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


@dataclass
class Settings:
    scene_threshold: float
    crop_focus: str
    overlap_percent: float
    fade_curve: str
    auto_open_output: bool


class FFmpegRunner:
    def __init__(self):
        self._lock = threading.Lock()
        self._procs: List[subprocess.Popen] = []
        self.ffmpeg_bin = self._resolve_binary("ffmpeg")
        self.ffprobe_bin = self._resolve_binary("ffprobe")

    @staticmethod
    def _resolve_binary(name: str) -> str:
        candidates = []
        script_dir = Path(__file__).resolve().parent
        candidates += [script_dir / f"{name}.exe", script_dir / name]
        if getattr(sys, "frozen", False):
            app_dir = Path(sys.executable).resolve().parent
            candidates += [app_dir / f"{name}.exe", app_dir / name]
            meipass = getattr(sys, "_MEIPASS", None)
            if meipass:
                mp = Path(meipass)
                candidates += [mp / f"{name}.exe", mp / name]
        cwd = Path.cwd()
        candidates += [cwd / f"{name}.exe", cwd / name]
        for c in candidates:
            if c.exists():
                return str(c)
        found = shutil.which(name)
        if found:
            return found
        found_exe = shutil.which(f"{name}.exe")
        if found_exe:
            return found_exe
        return name

    def run(self, cmd: List[str], cwd: Optional[Path] = None):
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=str(cwd) if cwd else None, text=True)
        with self._lock:
            self._procs.append(proc)
        out = []
        try:
            for line in proc.stdout:
                out.append(line)
            rc = proc.wait()
        finally:
            with self._lock:
                if proc in self._procs:
                    self._procs.remove(proc)
        if rc != 0:
            raise RuntimeError("Lệnh thất bại:\n" + " ".join(cmd) + "\n" + "".join(out)[-4000:])
        return "".join(out)

    def kill_all(self):
        with self._lock:
            for p in list(self._procs):
                try:
                    p.kill()
                except Exception:
                    pass
            self._procs.clear()


class ProcessingWorker(QThread):
    log = Signal(str)
    progress = Signal(int)
    done = Signal()

    def __init__(self, videos: List[Path], images: List[Path], output_dir: Path, settings: Settings):
        super().__init__()
        self.videos = videos
        self.images = images
        self.output_dir = output_dir
        self.settings = settings
        self._stop = False
        self.runner = FFmpegRunner()

    def stop(self):
        self._stop = True

    def hard_stop(self):
        self._stop = True
        self.runner.kill_all()

    def run(self):
        self.output_dir.mkdir(parents=True, exist_ok=True)
        total = max(len(self.videos), 1)
        for i, video in enumerate(self.videos, start=1):
            if self._stop:
                break
            try:
                img = random.choice(self.images)
                self.process_video(video, img)
                self.log.emit(f"✅ Xong: {video.name}")
            except Exception as e:
                self.log.emit(f"❌ Lỗi {video.name}: {e}")
            self.progress.emit(int(i * 100 / total))
        self.done.emit()

    def _ffprobe_json(self, path: Path):
        cmd = [self.runner.ffprobe_bin, "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)]
        out = self.runner.run(cmd)
        return json.loads(out)

    def _video_dims(self, path: Path):
        data = self._ffprobe_json(path)
        stream = next(s for s in data["streams"] if s.get("codec_type") == "video")
        return int(stream["width"]), int(stream["height"])

    def _scene_ranges(self, video: Path):
        vm = VideoManager([str(video)])
        sm = SceneManager()
        sm.add_detector(ContentDetector(threshold=self.settings.scene_threshold))
        vm.start()
        sm.detect_scenes(frame_source=vm)
        scenes = sm.get_scene_list()
        vm.release()
        segs = []
        for st, en in scenes:
            segs.append((st.get_seconds(), en.get_seconds()))
        return segs

    def _fallback_segments(self, duration: float):
        segs = []
        t = 0.0
        while t < duration:
            d = random.uniform(3.0, 5.0)
            end = min(duration, t + d)
            segs.append((t, end))
            t = end
        return segs

    def _duration(self, video: Path):
        data = self._ffprobe_json(video)
        return float(data["format"]["duration"])

    def _safe_output_name(self, stem: str) -> str:
        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", stem).strip().strip(".")
        return cleaned or "output_video"

    def _validate_output_file(self, out_file: Path):
        if not out_file.exists():
            raise RuntimeError(f"File output không tồn tại: {out_file}")
        if out_file.stat().st_size < 1024:
            raise RuntimeError(f"File output quá nhỏ/bị lỗi: {out_file}")
        probe = self._ffprobe_json(out_file)
        streams = probe.get("streams", [])
        has_video = any(s.get("codec_type") == "video" for s in streams)
        if not has_video:
            raise RuntimeError(f"Output không có video stream hợp lệ: {out_file}")

    def process_video(self, video: Path, image: Path):
        self.log.emit(f"Đang xử lý: {video.name} | Ảnh: {image.name}")
        with tempfile.TemporaryDirectory(prefix="vshuffle_") as td:
            td = Path(td)
            audio = td / "audio.aac"
            self.runner.run([self.runner.ffmpeg_bin, "-y", "-i", str(video), "-vn", "-c:a", "aac", str(audio)])

            scenes = self._scene_ranges(video)
            if len(scenes) <= 1:
                scenes = self._fallback_segments(self._duration(video))
                self.log.emit(f"Fallback segment: {len(scenes)} đoạn")

            seg_files = []
            for idx, (st, en) in enumerate(scenes):
                if en - st < 0.2:
                    continue
                seg = td / f"seg_{idx:04d}.mp4"
                self.runner.run([
                    self.runner.ffmpeg_bin, "-y", "-ss", f"{st:.3f}", "-to", f"{en:.3f}", "-i", str(video),
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-an", str(seg)
                ])
                seg_files.append(seg)
            if not seg_files:
                raise RuntimeError("Không cắt được segment nào")

            head = seg_files[:1]
            tail = seg_files[1:]
            random.shuffle(tail)
            ordered = head + tail

            list_txt = td / "concat.txt"
            list_txt.write_text("\n".join([f"file '{p.as_posix()}'" for p in ordered]), encoding="utf-8")
            shuffled = td / "shuffled.mp4"
            self.runner.run([self.runner.ffmpeg_bin, "-y", "-f", "concat", "-safe", "0", "-i", str(list_txt), "-c", "copy", str(shuffled)])

            w, h = self._video_dims(shuffled)
            overlap_h = max(0, int(round(h * self.settings.overlap_percent / 100.0)))
            image_total_h = int(round(h * 0.35))
            main_h = h - image_total_h  # cố định 65% H
            visible_video_total = main_h + overlap_h
            video_shift_y = h - visible_video_total
            if main_h <= 0 or image_total_h <= 0 or visible_video_total > h:
                raise RuntimeError("Overlap % làm layout không hợp lệ")

            focus_expr = {
                "top": "0",
                "center": "(ih-oh)/2",
                "bottom": "ih-oh",
            }[self.settings.crop_focus]
            fade_expr = {
                "linear": f"255*(1-Y/{max(overlap_h,1)})",
                "smooth": f"255*pow(1-Y/{max(overlap_h,1)},1.5)",
                "strong": f"255*pow(1-Y/{max(overlap_h,1)},2)",
            }[self.settings.fade_curve]

            filters = [
                f"[1:v]scale={w}:-1,crop={w}:{image_total_h}:0:{focus_expr}[img]",
                f"[0:v]crop={w}:{visible_video_total}:0:{video_shift_y}[vidvis]",
                f"[vidvis]crop={w}:{main_h}:0:0[main]",
            ]
            if overlap_h > 0:
                filters.append(f"[vidvis]crop={w}:{overlap_h}:0:{main_h},format=yuva420p,geq=lum='p(X,Y)':a='{fade_expr}'[fade]")
                filters.append(f"[imgpad][main]overlay=0:0[v1]")
                filters.append(f"[v1][fade]overlay=0:{main_h}[vout]")
            else:
                filters.append(f"[imgpad][main]overlay=0:0[vout]")
            filters.insert(2, f"color=c=black:s={w}x{h}:d=1[base]")
            filters.insert(3, f"[base][img]overlay=0:{h-image_total_h}[imgpad]")
            fc = ";".join(filters)

            composed = td / "composed.mp4"
            self.runner.run([
                self.runner.ffmpeg_bin, "-y", "-i", str(shuffled), "-i", str(image),
                "-filter_complex", fc, "-map", "[vout]", "-an", "-c:v", "libx264", "-preset", "medium", "-crf", "18", str(composed)
            ])

            safe_name = self._safe_output_name(video.stem)
            out = self.output_dir.resolve() / f"{safe_name}_processed.mp4"
            tmp_out = td / "final_output.mp4"
            try:
                self.runner.run([self.runner.ffmpeg_bin, "-y", "-i", str(composed), "-i", str(audio), "-c:v", "copy", "-c:a", "aac", str(tmp_out)])
            except Exception:
                self.runner.run([self.runner.ffmpeg_bin, "-y", "-i", str(composed), "-i", str(audio), "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-c:a", "aac", str(tmp_out)])
            self.output_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(tmp_out), str(out))
            self._validate_output_file(out)
            self.log.emit(f"📁 Output: {out}")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Auto Video Shuffle + Image Compositor")
        self.settings_store = QSettings("videoaff2", "auto_shuffle_tool")
        self.worker: Optional[ProcessingWorker] = None

        self.video_list = QListWidget()
        self.image_list = QListWidget()
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.progress = QProgressBar()

        self.scene_threshold = QSlider(Qt.Horizontal)
        self.scene_threshold.setRange(10, 80)
        self.scene_threshold.setValue(27)
        self.scene_value_label = QLabel(str(self.scene_threshold.value()))
        self.scene_threshold.valueChanged.connect(lambda v: self.scene_value_label.setText(str(v)))

        self.overlap_slider = QSlider(Qt.Horizontal)
        self.overlap_slider.setRange(0, 20)
        self.overlap_slider.setValue(5)
        self.overlap_value_label = QLabel(f"{self.overlap_slider.value()}%")
        self.overlap_slider.valueChanged.connect(lambda v: self.overlap_value_label.setText(f"{v}%"))

        self.focus_combo = QComboBox(); self.focus_combo.addItems(["top", "center", "bottom"])
        self.fade_combo = QComboBox(); self.fade_combo.addItems(["linear", "smooth", "strong"])
        self.auto_open = QCheckBox("Tự mở thư mục output sau khi xong")

        default_out = self._default_output_dir()
        self.output_dir = Path(self.settings_store.value("last_openable_output", str(default_out)))
        self.output_label = QLabel(str(self.output_dir))

        self._build_ui()

    @staticmethod
    def _default_output_dir() -> Path:
        if getattr(sys, "frozen", False):
            base = Path(sys.executable).resolve().parent
        else:
            base = Path(__file__).resolve().parent
        return base / "output_processed"

    def _build_ui(self):
        root = QWidget(); self.setCentralWidget(root)
        lay = QVBoxLayout(root)

        btns = QHBoxLayout()
        for text, fn in [
            ("Thêm video", self.add_videos), ("Thêm ảnh", self.add_images), ("Xóa", self.remove_selected),
            ("Bắt đầu", self.start), ("Dừng", self.stop), ("Kết thúc", self.hard_stop), ("Mở thư mục output", self.open_output)
        ]:
            b = QPushButton(text); b.clicked.connect(fn); btns.addWidget(b)
        lay.addLayout(btns)

        grid = QGridLayout()
        grid.addWidget(QLabel("Danh sách video"), 0, 0); grid.addWidget(QLabel("Danh sách ảnh"), 0, 1)
        grid.addWidget(self.video_list, 1, 0); grid.addWidget(self.image_list, 1, 1)
        lay.addLayout(grid)

        out_l = QHBoxLayout(); choose = QPushButton("Chọn output"); choose.clicked.connect(self.choose_output)
        out_l.addWidget(QLabel("Output:")); out_l.addWidget(self.output_label); out_l.addWidget(choose); lay.addLayout(out_l)

        box = QGroupBox("Thiết lập")
        gl = QGridLayout(box)
        gl.addWidget(QLabel("Độ nhạy scene"), 0, 0); gl.addWidget(self.scene_threshold, 0, 1); gl.addWidget(self.scene_value_label, 0, 2)
        gl.addWidget(QLabel("Crop ảnh"), 1, 0); gl.addWidget(self.focus_combo, 1, 1)
        gl.addWidget(QLabel("Overlap %"), 2, 0); gl.addWidget(self.overlap_slider, 2, 1); gl.addWidget(self.overlap_value_label, 2, 2)
        gl.addWidget(QLabel("Fade kiểu"), 3, 0); gl.addWidget(self.fade_combo, 3, 1)
        gl.addWidget(self.auto_open, 4, 0, 1, 2)
        lay.addWidget(box)

        lay.addWidget(self.progress)
        lay.addWidget(self.log_box)

    def add_videos(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Chọn video", "", "Video (*.mp4 *.mov *.avi *.mkv)")
        for f in files:
            self.video_list.addItem(f)

    def add_images(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Chọn ảnh", "", "Ảnh (*.jpg *.jpeg *.png *.bmp *.webp)")
        for f in files:
            self.image_list.addItem(f)

    def remove_selected(self):
        targets = [self.video_list, self.image_list]
        removed = False
        for lst in targets:
            rows = sorted({i.row() for i in lst.selectedIndexes()}, reverse=True)
            if rows:
                removed = True
                for r in rows:
                    lst.takeItem(r)
        if not removed:
            for lst in targets:
                lst.clear()

    def choose_output(self):
        d = QFileDialog.getExistingDirectory(self, "Chọn thư mục output")
        if d:
            self.output_dir = Path(d)
            self.output_label.setText(d)
            self.settings_store.setValue("last_openable_output", d)

    def open_output(self):
        self.output_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.output_dir)))

    def _current_settings(self):
        return Settings(
            scene_threshold=float(self.scene_threshold.value()),
            crop_focus=self.focus_combo.currentText(),
            overlap_percent=float(self.overlap_slider.value()),
            fade_curve=self.fade_combo.currentText(),
            auto_open_output=self.auto_open.isChecked(),
        )

    def start(self):
        videos = [Path(self.video_list.item(i).text()) for i in range(self.video_list.count())]
        images = [Path(self.image_list.item(i).text()) for i in range(self.image_list.count())]
        if not videos or not images:
            QMessageBox.warning(self, "Thiếu dữ liệu", "Vui lòng thêm video và ảnh.")
            return
        ffmpeg_path = FFmpegRunner._resolve_binary("ffmpeg")
        ffprobe_path = FFmpegRunner._resolve_binary("ffprobe")
        missing = []
        if not Path(ffmpeg_path).exists() and shutil.which(ffmpeg_path) is None:
            missing.append("ffmpeg")
        if not Path(ffprobe_path).exists() and shutil.which(ffprobe_path) is None:
            missing.append("ffprobe")
        if missing:
            QMessageBox.critical(
                self,
                "Thiếu công cụ FFmpeg",
                "Không tìm thấy: "
                + ", ".join(missing)
                + "\\nHãy đặt ffmpeg/ffprobe vào PATH hoặc cùng thư mục với file chạy (.exe).",
            )
            return
        self.log_box.clear()
        self.progress.setValue(0)
        self.worker = ProcessingWorker(videos, images, self.output_dir, self._current_settings())
        self.worker.log.connect(self.log_box.append)
        self.worker.progress.connect(self.progress.setValue)
        self.worker.done.connect(self._on_done)
        self.worker.start()

    def stop(self):
        if self.worker:
            self.worker.stop()
            self.log_box.append("Đã yêu cầu dừng sau video hiện tại.")

    def hard_stop(self):
        if self.worker:
            self.worker.hard_stop()
            self.log_box.append("Đã kill toàn bộ tiến trình ffmpeg và dừng queue.")

    def _on_done(self):
        self.log_box.append("Hoàn tất queue.")
        if self.worker and self.worker.settings.auto_open_output:
            self.open_output()


def main():
    app = QApplication(sys.argv)
    w = MainWindow()
    w.resize(1200, 800)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
