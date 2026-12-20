import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from streamclipper.render import _serial_video_render


class SerialRenderTests(unittest.TestCase):
    def test_exact_timeline_and_copy_mux(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            calls, sizes = [], {}
            def run(cmd, *args, **kwargs):
                path = Path(cmd[-1])
                calls.append(cmd)
                if cmd[0] == "ffprobe":
                    n = sizes[path]
                    stream = dict(nb_frames=str(n), width=1080, height=1920,
                                  codec_name="h264", profile="High", pix_fmt="yuv420p",
                                  sample_aspect_ratio="1:1", r_frame_rate="30/1",
                                  time_base="1/90000", duration_ts=n*3000)
                    return SimpleNamespace(stdout=json.dumps({"streams": [stream]}))
                if "-frames:v" in cmd:
                    sizes[path] = int(cmd[cmd.index("-frames:v")+1])
                else:
                    self.assertIn("file 'serial_000.mp4'\nduration 1.633333\n",
                                  (root/"serial.ffconcat").read_text())
                    self.assertEqual(cmd[cmd.index("-c:v")+1], "copy")
                    sizes[path] = 2299
                path.touch()
            with patch("streamclipper.render.run_cmd", side_effect=run):
                _serial_video_render(
                    [dict(a=1800,n=49,zoom=1),dict(a=0,n=2250,zoom=1)],
                    [dict(a0=1800,idx=[0]),dict(a0=0,idx=[1])],
                    root/"main.mp4",root/"cam.mp4",dict(width=1080,height=1248),
                    (1080,1920),30,lambda L,p:["-i",str(p)],root/"audio.wav",
                    "aresample=48000",root,root/"out.mp4","test")
            encodes = [c for c in calls if "-frames:v" in c]
            self.assertEqual(len(encodes), 2)
            for cmd in encodes:
                self.assertEqual(cmd.count("-i"),2)
                self.assertEqual(cmd[cmd.index("-crf")+1],"20")
                self.assertIn("-an",cmd)
            self.assertIn("setpts=N+49", encodes[1][encodes[1].index("-filter_complex")+1])
            self.assertFalse(list(root.glob("serial_*")))
            self.assertFalse((root/"serial.ffconcat").exists())

    def test_failed_piece_does_not_mux(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            def fail(cmd, *args, **kwargs):
                Path(cmd[-1]).touch()
                raise RuntimeError("guard")
            with patch("streamclipper.render.run_cmd", side_effect=fail) as run:
                with self.assertRaisesRegex(RuntimeError, "guard"):
                    _serial_video_render(
                        [dict(a=0,n=30,zoom=1)],[dict(a0=0,idx=[0])],
                        root/"main.mp4",None,dict(width=1080,height=1920),
                        (1080,1920),30,lambda L,p:["-i",str(p)],root/"audio.wav",
                        "aresample=48000",root,root/"out.mp4","test")
                self.assertEqual(run.call_count,1)
            self.assertFalse((root/"out.mp4").exists())
            self.assertFalse(list(root.glob("serial_*")))
