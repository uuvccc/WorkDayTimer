import random
import unittest

from app.ui import ascii_aquarium


class TestFishRandomSwim(unittest.TestCase):
    """鱼缸模拟：网格永不变形、鱼永不越界、画面确实在变。"""

    def _tank(self, width=40, height=12, fish_count=4):
        return ascii_aquarium.FishTank(
            width, height, fish_count=fish_count, rng=random.Random(20261225))

    def test_frame_grid_is_rectangular(self):
        """每帧必须是等高、等宽的网格，否则逐帧播放会跳动。"""
        tank = self._tank()
        for _ in range(50):
            frame = tank.next_frame()
            self.assertEqual(len(frame), tank.height)
            for row in frame:
                self.assertEqual(len(row), tank.width)

    def test_fish_never_leave_grid(self):
        """长时间游动后每条鱼仍在网格内（撞边界会被夹回并反弹）。"""
        tank = self._tank()
        for _ in range(2000):
            tank.step(0.1)
            for fish in tank.fish:
                self.assertGreaterEqual(fish.row, 0)
                self.assertLess(fish.row, tank.height)
                self.assertGreaterEqual(fish.x, 0)
                self.assertLessEqual(fish.x, max(0, tank.width - fish.length))

    def test_fish_never_share_a_row(self):
        """一鱼一行：同行两条鱼会把字符互相盖成乱码，所以行号必须互不相同。"""
        tank = self._tank()
        for _ in range(500):
            tank.step(0.1)
            rows = [fish.row for fish in tank.fish]
            self.assertEqual(len(rows), len(set(rows)))

    def test_row_change_uses_free_row(self):
        """随机换行只在相邻空闲行之间发生，不会骑到别的鱼身上。"""
        tank = self._tank(fish_count=3)
        for _ in range(500):
            before = {id(f): f.row for f in tank.fish}
            tank.step(0.1)
            for fish in tank.fish:
                self.assertLessEqual(abs(fish.row - before[id(fish)]), 1)

    def test_initial_rows_are_spread(self):
        """开局行号等距铺开，不会几条鱼全挤在鱼缸上半部分。"""
        tank = self._tank()
        rows = sorted(fish.row for fish in tank.fish)
        self.assertGreaterEqual(rows[-1] - rows[0], tank.height // 2)

    def test_frames_change_over_time(self):
        """鱼是随机游动的，连续帧不应该一直相同。"""
        tank = self._tank(fish_count=1)
        frames = {tuple(tank.next_frame()) for _ in range(30)}
        self.assertGreater(len(frames), 1)

    def test_direction_flips_both_ways(self):
        """随机掉头会让同一条鱼出现左向和右向两种形状。"""
        tank = self._tank(fish_count=4)
        seen = set()
        for _ in range(400):
            tank.step(0.1)
            seen.update(fish.text for fish in tank.fish)
        self.assertGreater(len(seen), 1)

    def test_deterministic_with_seeded_rng(self):
        """同一随机种子下轨迹可复现，方便调试与测试。"""
        first = self._tank(fish_count=2)
        second = self._tank(fish_count=2)
        for _ in range(20):
            self.assertEqual(first.next_frame(), second.next_frame())

    def test_render_is_pure(self):
        """render() 只画当前状态，不推进模拟。"""
        tank = self._tank()
        self.assertEqual(tank.render(), tank.render())


class TestAquariumSettings(unittest.TestCase):
    """触发参数与场景包装：主窗口依赖这些字段决定概率/时长/播放。"""

    def test_chance_and_duration(self):
        self.assertAlmostEqual(ascii_aquarium.AQUARIUM_CHANCE, 0.10)
        self.assertEqual(ascii_aquarium.AQUARIUM_DURATION, 180)

    def test_scene_dict_shape(self):
        tank = ascii_aquarium.FishTank(30, 10)
        scene = ascii_aquarium.build_scene(tank)
        self.assertIs(scene["_tank"], tank)
        self.assertEqual(scene["frames"], [])
        self.assertGreater(scene["fps"], 0)
        self.assertRegex(scene["color"], r"^#[0-9A-Fa-f]{6}$")
        # 富文本渲染才能让每条鱼用上各自的随机颜色
        self.assertTrue(scene["rainbow"])

    def test_fish_colors_are_random(self):
        """每条鱼颜色随机取自调色板，一缸里不会全是同一种颜色。"""
        colors = set()
        for _ in range(20):
            tank = ascii_aquarium.FishTank(60, 20)
            colors.update(fish.color for fish in tank.fish)
            for fish in tank.fish:
                self.assertIn(fish.color, ascii_aquarium.FISH_COLORS)
        self.assertGreater(len(colors), 1)

    def test_no_duplicate_colors_in_one_tank(self):
        """一缸里颜色不重复（鱼数不超过调色板时），鱼群看起来才多彩。"""
        for _ in range(20):
            tank = ascii_aquarium.FishTank(40, 12, fish_count=4)
            colors = [fish.color for fish in tank.fish]
            self.assertEqual(len(colors), len(set(colors)))

    def test_row_colors_follow_fish_rows(self):
        """行色与鱼所在行一一对应，空行用默认色，长度等于网格高度。"""
        tank = ascii_aquarium.FishTank(40, 12, fish_count=4)
        for _ in range(20):
            tank.step(0.1)
            colors = tank.row_colors()
            self.assertEqual(len(colors), tank.height)
            for fish in tank.fish:
                self.assertEqual(colors[fish.row], fish.color)
            empty_rows = set(range(tank.height)) - {f.row for f in tank.fish}
            for row in empty_rows:
                self.assertEqual(colors[row], ascii_aquarium.SCENE_COLOR)

    def test_fish_count_is_random_within_range(self):
        """鱼数在区间内随机：每次进鱼缸数量不一样，且始终落在 [MIN, MAX]。"""
        counts = {len(ascii_aquarium.FishTank(60, 20).fish) for _ in range(40)}
        self.assertGreater(len(counts), 1)
        self.assertGreaterEqual(min(counts), ascii_aquarium.FISH_COUNT_MIN)
        self.assertLessEqual(max(counts), ascii_aquarium.FISH_COUNT_MAX)

    def test_fish_count_capped_by_rows(self):
        """一鱼一行：行数不够时鱼数被行数压住。"""
        self.assertLessEqual(len(ascii_aquarium.FishTank(60, 2).fish), 2)

    def test_species_and_size_are_random(self):
        """鱼种随机，体型（形状长度）也跟着不同。"""
        texts, lengths = set(), set()
        for _ in range(40):
            tank = ascii_aquarium.FishTank(60, 20)
            texts.update(fish.text for fish in tank.fish)
            lengths.update(fish.length for fish in tank.fish)
        self.assertGreater(len(texts), len(ascii_aquarium.FISH_SPECIES) // 2)
        self.assertGreater(len(lengths), 1)

    def test_species_variants_have_equal_length(self):
        """同一鱼种左右形状长度必须相同，否则掉头时鱼身会突然缩水。"""
        for left, right in ascii_aquarium.FISH_SPECIES:
            self.assertEqual(len(left), len(right), f"{left} / {right}")

    def test_species_fit_narrow_tank(self):
        """窄鱼缸只放得下的鱼种，避免大鱼撑满整行。"""
        tank = ascii_aquarium.FishTank(5, 5)
        for fish in tank.fish:
            self.assertLessEqual(fish.length, tank.width)


if __name__ == '__main__':
    unittest.main()
