"""ASCII 鱼缸：程序实时生成的动态场景（鱼随机游动，没有固定路线）。

与 ``ascii_art`` 里那些从文件加载的静态帧场景不同，鱼缸没有预置帧序列：
每条鱼各自持有位置、朝向与速度，播放时由 ``FishTank.next_frame()`` 按当前
状态现画一张字符网格，所以每条鱼每时每刻的轨迹都不一样。

本模块是纯 Python（不依赖 Qt），网格尺寸由调用方按宠物窗口的字符容量给出；
抽中概率 / 播放时长 / 帧率 / 鱼形等常量都集中在这里，调数值只改本文件。
"""
import random

# 场景名：主窗口用它向自己的 _scene_of() 取场景字典
AQUARIUM_SCENE_NAME = "aquarium"

# 主窗口每 60s 掷一次骰：抽中鱼缸的概率与播放时长（秒）
AQUARIUM_CHANCE = 0.10
AQUARIUM_DURATION = 180

# 播放帧率：比文件动画快，游动才连贯
AQUARIUM_FPS = 10

# 单色风格主色（与宠物其他动画一致，纯黑）
SCENE_COLOR = "#000000"

# 每条鱼给出「朝左 / 朝右」两个形状。不用字符串反转：反转会让鱼鳍方向
# 和嘴部符号错乱，"<°)))><" 反转成 "><)))°>" 完全不像鱼。
FISH_SHAPES = (
    ("<><", "><>"),
    ("<')))><", "><((('>"),
    ("<o)))><", "><(((o>"),
)


class Fish:
    """一条鱼：位置 (x 浮点列坐标, row 行号) + 朝向 + 速度。"""

    # 每秒随机掉头 / 换行的概率（乘 dt）
    TURN_CHANCE = 0.15
    ROW_CHANCE = 0.35
    # 游速区间：每秒游过的字符数
    MIN_SPEED = 2.5
    MAX_SPEED = 7.0

    def __init__(self, width, row, rng):
        self._rng = rng
        self._shape = rng.randrange(len(FISH_SHAPES))
        self.row = row
        self.x = float(rng.randrange(0, max(1, width - self.length)))
        self.speed = rng.uniform(self.MIN_SPEED, self.MAX_SPEED)
        self.direction = rng.choice((-1, 1))

    @property
    def length(self):
        return len(FISH_SHAPES[self._shape][1])

    @property
    def column(self):
        """当前贴图的起始列（四舍五入到字符格）。"""
        return int(round(self.x))

    @property
    def text(self):
        """按朝向取形状：朝右用右向鱼，朝左用左向鱼。"""
        left, right = FISH_SHAPES[self._shape]
        return right if self.direction > 0 else left

    def advance(self, dt, width):
        """水平推进 dt 秒：随机掉头，撞到左右边界就反弹。"""
        if self._rng.random() < self.TURN_CHANCE * dt:
            self.direction *= -1
        self.x += self.direction * self.speed * dt
        limit = max(0, width - self.length)
        if self.x < 0:
            self.x = 0.0
            self.direction = 1
        elif self.x > limit:
            self.x = float(limit)
            self.direction = -1


class FishTank:
    """一缸鱼：step() 推进状态，next_frame() 直接返回当前画面。

    每条鱼独占一行：同一行上叠两条鱼，鱼身字符会互相覆盖成乱码形状，
    所以初始行号洗牌分配，换行时也只挑没有被其他鱼占用的行。
    """

    def __init__(self, width, height, fish_count=None, rng=None):
        self.width = max(4, int(width))
        self.height = max(1, int(height))
        self._rng = rng or random.Random()
        if fish_count is None:
            # 按宽度决定鱼数：太窄放不下，太宽又显得空
            fish_count = max(3, min(5, self.width // 12))
        rows = list(range(self.height))
        self._rng.shuffle(rows)
        if fish_count <= len(rows):
            # 初始行号等距铺开：纯随机容易让几条鱼全挤在上半部分，显得空荡
            rows = [int(round((i + 0.5) * self.height / fish_count - 0.5))
                    for i in range(fish_count)]
        self.fish = [Fish(self.width, rows[i % len(rows)], self._rng)
                     for i in range(fish_count)]

    def step(self, dt):
        for fish in self.fish:
            fish.advance(dt, self.width)
        for fish in self.fish:
            if self._rng.random() < Fish.ROW_CHANCE * dt:
                self._maybe_change_row(fish)

    def _maybe_change_row(self, fish):
        """随机换到相邻且空闲的一行；目标行有鱼就原地不动。"""
        target = min(max(fish.row + self._rng.choice((-1, 1)), 0), self.height - 1)
        if target != fish.row and all(other.row != target for other in self.fish):
            fish.row = target

    def next_frame(self):
        """推进一帧并返回画面（list[str]，每行等宽）。"""
        self.step(1.0 / AQUARIUM_FPS)
        return self.render()

    def render(self):
        """把当前所有鱼画到空白网格上，越界字符（鱼头/鱼尾出画）自动截掉。"""
        canvas = [[" "] * self.width for _ in range(self.height)]
        for fish in self.fish:
            row = canvas[fish.row]
            for offset, char in enumerate(fish.text):
                col = fish.column + offset
                if 0 <= col < self.width:
                    row[col] = char
        return ["".join(row) for row in canvas]


def build_scene(tank):
    """把一缸鱼包装成 ascii_art 风格的场景字典。

    主窗口的播放器共用场景里的 fps / color / 底部文件名逻辑，
    动态场景与静态帧的区别只在于 frames 为空、改由 _tank 现算。
    """
    return {
        "color": SCENE_COLOR,
        "fps": AQUARIUM_FPS,
        "rainbow": False,
        "frames": [],
        "_filename": AQUARIUM_SCENE_NAME,
        "_tank": tank,
    }
