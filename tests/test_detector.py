import unittest

from video_capture.detector import DetectorSettings, EndOfTapeDetector
from video_capture.main_window import safe_name


class DetectorTest(unittest.TestCase):
    def make(self, **kw):
        return EndOfTapeDetector(DetectorSettings(hold_seconds=30, **kw))

    def test_blank_leader_does_not_trigger(self):
        d = self.make()
        for t in range(100):
            d.update_video(t, 0.0)
            d.update_audio(t, -80)
        self.assertFalse(d.is_end(99))

    def test_end_after_content(self):
        d = self.make()
        d.update_video(0, 0.04)
        d.update_audio(0, -25)
        for t in range(10, 41):
            d.update_video(t, 0.0)
            d.update_audio(t, -80)
        self.assertFalse(d.is_end(39))
        self.assertTrue(d.is_end(40))

    def test_sound_over_blank_picture_keeps_recording(self):
        d = self.make()
        d.update_video(0, 0.04)
        for t in range(10, 100):
            d.update_video(t, 0.0)
            d.update_audio(t, -30)
        self.assertFalse(d.is_end(99))

    def test_picture_only_mode(self):
        d = self.make(require_silence=False)
        d.update_video(0, 0.04)
        for t in range(10, 41):
            d.update_video(t, 0.0)
            d.update_audio(t, -30)
        self.assertTrue(d.is_end(40))

    def test_content_resets(self):
        d = self.make()
        d.update_video(0, 0.04)
        for t in range(10, 30):
            d.update_video(t, 0.0)
            d.update_audio(t, -80)
        d.update_video(30, 0.03)
        d.update_video(31, 0.0)
        self.assertEqual(d.blank_for(31), 0.0)

    def test_resume_after_dropout(self):
        d = self.make()
        d.update_video(0, 0.04)
        for t in range(10, 25):  # blank before the dropout
            d.update_video(t, 0.0)
            d.update_audio(t, -80)
        d.resume()  # reconnected at t=50: the gap must not count as blank
        self.assertTrue(d.armed)
        self.assertFalse(d.is_end(50))
        for t in range(50, 81):
            d.update_video(t, 0.0)
            d.update_audio(t, -80)
        self.assertTrue(d.is_end(80))


class NameTest(unittest.TestCase):
    def test_safe_name(self):
        self.assertEqual(safe_name(" Boda / Wedding 1994 "), "Boda-Wedding-1994")
        self.assertEqual(safe_name("///"), "tape")


if __name__ == "__main__":
    unittest.main()
