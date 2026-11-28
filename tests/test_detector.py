import unittest

from video_capture.detector import DetectorSettings, EndOfTapeDetector
from video_capture.engine import picture_stats
from video_capture.main_window import safe_name


class DetectorTest(unittest.TestCase):
    def make(self, **kw):
        return EndOfTapeDetector(DetectorSettings(hold_seconds=30, **kw))

    def test_blank_leader_does_not_trigger(self):
        d = self.make()
        for t in range(100):
            d.update_video(t, 2)
            d.update_audio(t, -80)
        self.assertFalse(d.is_end(99))

    def test_end_after_content(self):
        d = self.make()
        d.update_video(0, 80)
        d.update_audio(0, -25)
        for t in range(10, 41):
            d.update_video(t, 2)
            d.update_audio(t, -80)
        self.assertFalse(d.is_end(39))
        self.assertTrue(d.is_end(40))

    def test_sound_over_blank_picture_keeps_recording(self):
        d = self.make()
        d.update_video(0, 80)
        for t in range(10, 100):
            d.update_video(t, 2)
            d.update_audio(t, -30)
        self.assertFalse(d.is_end(99))

    def test_picture_only_mode(self):
        d = self.make(require_silence=False)
        d.update_video(0, 80)
        for t in range(10, 41):
            d.update_video(t, 2)
            d.update_audio(t, -30)
        self.assertTrue(d.is_end(40))

    def test_content_resets(self):
        d = self.make()
        d.update_video(0, 80)
        for t in range(10, 30):
            d.update_video(t, 2)
            d.update_audio(t, -80)
        d.update_video(30, 60)
        d.update_video(31, 2)
        self.assertEqual(d.blank_for(31), 0.0)

    def test_frozen_picture_counts_as_blank(self):
        d = self.make()
        d.update_video(0, 80, 12.0)  # moving content arms it
        for t in range(10, 41):
            d.update_video(t, 80, 0.3)  # detailed but frozen (e.g. a menu screen)
            d.update_audio(t, -80)
        self.assertTrue(d.is_end(40))

    def test_still_but_noisy_content_is_not_blank(self):
        d = self.make()
        d.update_video(0, 80, 12.0)
        for t in range(10, 100):
            d.update_video(t, 80, 2.5)
            d.update_audio(t, -80)
        self.assertFalse(d.is_end(99))

    def test_resume_after_dropout(self):
        d = self.make()
        d.update_video(0, 80)
        for t in range(10, 25):  # blank before the dropout
            d.update_video(t, 2)
            d.update_audio(t, -80)
        d.resume()  # reconnected at t=50: the gap must not count as blank
        self.assertTrue(d.armed)
        self.assertFalse(d.is_end(50))
        for t in range(50, 81):
            d.update_video(t, 2)
            d.update_audio(t, -80)
        self.assertTrue(d.is_end(80))


    def test_blank_picture_for_autostart(self):
        d = self.make()
        self.assertTrue(d.is_blank_picture(2, 12.0))  # flat (idle blue screen)
        self.assertTrue(d.is_blank_picture(80, 0.3))  # frozen
        self.assertFalse(d.is_blank_picture(80, 12.0))  # tape playing


class PictureStatsTest(unittest.TestCase):
    W, H, STRIDE = 180, 144, 180

    def frame(self, pixel):
        return bytes(pixel(x, y) for y in range(self.H) for x in range(self.W))

    def test_osd_screen_is_flat(self):
        def osd(x, y):
            if x > 170:
                return 16  # black side bar (ignored margin)
            if 60 <= y < 66 and 40 <= x < 120:
                return 235  # a line of white menu text
            return 78 + (x * 7 + y * 3) % 3  # blue background with a little noise
        _avg, spread = picture_stats(self.frame(osd), self.W, self.H, self.STRIDE)
        self.assertLess(spread, 5)

    def test_gradient_content_is_not_flat(self):
        _avg, spread = picture_stats(self.frame(lambda x, y: 30 + x), self.W, self.H, self.STRIDE)
        self.assertGreater(spread, 40)


class NameTest(unittest.TestCase):
    def test_safe_name(self):
        self.assertEqual(safe_name(" Boda / Wedding 1994 "), "Boda-Wedding-1994")
        self.assertEqual(safe_name("///"), "tape")


if __name__ == "__main__":
    unittest.main()
