"""将独立图与透明图层处理成页面使用的尺寸。"""
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps


_MATTE_SESSION = None


def clear_transparent_rgb(image, threshold=32):
    """把近透明像素的 RGB 清零，避免浏览器缩放时把色幕颜色混回来。"""
    red, green, blue, alpha = image.convert("RGBA").split()
    clear = alpha.point(lambda value: 255 if value < threshold else 0)
    black = Image.new("L", image.size, 0)
    red = Image.composite(black, red, clear)
    green = Image.composite(black, green, clear)
    blue = Image.composite(black, blue, clear)
    return Image.merge("RGBA", (red, green, blue, alpha))


def despill_green(image):
    """把绿溢色压回红蓝上限，并把全透明像素的 RGB 清零。

    只去溢色不够：alpha=0 的像素仍可能带绿色 RGB，浏览器缩放时会把它们
    混进头发边缘，看起来还是绿的。全球面都要压：绿幕反光会落在眼镜框、
    衣领这些远离轮廓的主体内部，只处理边缘带清不掉。
    """
    red, green, blue, alpha = image.convert("RGBA").split()
    # 压到红蓝均值而不是 max(R,B)：绿幕溢色常落在米色裙摆和肤色上，
    # 压到 max 会留下明显的橄榄黄，压到均值才能回到自然的暖中性色。
    limit = ImageChops.add(red, blue, scale=2.0)
    green = ImageChops.darker(green, limit)
    clear = alpha.point(lambda value: 255 if value < 8 else 0)
    black = Image.new("L", image.size, 0)
    red = Image.composite(black, red, clear)
    green = Image.composite(black, green, clear)
    blue = Image.composite(black, blue, clear)
    return Image.merge("RGBA", (red, green, blue, alpha))


def _matte_session():
    """按需加载 ISNet 抠图模型；依赖或权重缺失时返回 None。"""
    global _MATTE_SESSION
    if _MATTE_SESSION is False:
        return None
    if _MATTE_SESSION is None:
        try:
            import numpy  # noqa: F401
            import onnxruntime
        except ImportError:
            _MATTE_SESSION = False
            return None
        import config
        if not config.MATTE_MODEL.is_file():
            _MATTE_SESSION = False
            return None
        options = onnxruntime.SessionOptions()
        options.log_severity_level = 3
        try:
            _MATTE_SESSION = onnxruntime.InferenceSession(
                str(config.MATTE_MODEL), sess_options=options,
                providers=["CPUExecutionProvider"])
        except (OSError, RuntimeError):
            # 权重正在下载或已损坏：退回色度抠图，不阻塞整条生图链路。
            _MATTE_SESSION = False
            return None
    return _MATTE_SESSION


def isnet_matte(image):
    """用 ISNet 输出软蒙版（L 模式，同原图尺寸）；不可用时返回 None。"""
    session = _matte_session()
    if session is None:
        return None
    import numpy
    sample = numpy.asarray(
        image.convert("RGB").resize((1024, 1024), Image.Resampling.LANCZOS),
        dtype=numpy.float32) / 255.0
    # rembg 的 ISNet 权重按 0.5 均值、1.0 标准差归一化；
    # 换成 ImageNet 的均值方差会把人物判成背景，只剩眼镜可见。
    sample = sample - 0.5
    sample = sample.transpose(2, 0, 1)[None]
    name = session.get_inputs()[0].name
    prediction = numpy.squeeze(session.run(None, {name: sample})[0])
    low, high = float(prediction.min()), float(prediction.max())
    if high <= low:
        return Image.new("L", image.size, 0)
    matte = ((prediction - low) / (high - low) * 255).astype(numpy.uint8)
    return Image.fromarray(matte, mode="L").resize(image.size, Image.Resampling.LANCZOS)


def outer_background(hard):
    """与画布边缘连通的背景区；轮廓围住的空洞返回 0。

    AI 蒙版会把并拢的双腿、鞋缝、腋下当成同一主体填实，表现为“粘连”。
    只允许它在外部背景上补发丝，轮廓内的空洞一律保持透明。
    """
    holes = ImageOps.invert(hard)
    surrounded = ImageOps.expand(holes, border=1, fill=255)
    ImageDraw.floodfill(surrounded, (0, 0), 127)
    outer = surrounded.crop((1, 1, hard.width + 1, hard.height + 1))
    return outer.point(lambda value: 255 if value == 127 else 0)


def refine_matte(image, hard):
    """用 ISNet 软蒙版修色度蒙版的边缘；不可靠时返回 None。

    纯 AI 蒙版在两类图上会翻车：
    白布微距整幅都是浅色，模型判成半透明；深色西装配绿幕，躯干被判成 50% 透明。
    所以这里把色度蒙版当可靠底稿：主体内部保持 255，只用 AI 补轮廓外
    的发丝和半透明边缘；AI 覆盖率明显偏离色度蒙版时整张退回色度结果。
    """
    soft = isnet_matte(image)
    if soft is None:
        return None
    soft = soft.point(lambda value: 0 if value < 24 else value)
    soft_area = soft.point(lambda value: 255 if value > 128 else 0).histogram()[255]
    hard_area = hard.histogram()[255]
    ratio = soft_area / max(hard_area, 1)
    if not 0.9 <= ratio <= 1.15:
        return None
    # 闸门用未掩码面积判断 AI 是否可靠；掩码只决定补边落在哪。
    soft = ImageChops.multiply(soft, outer_background(hard))
    return ImageChops.lighter(hard, soft)


def chroma_key(source, magenta=False):
    """去除色幕及肢体之间的色幕空隙。"""
    red, green, blue = source.convert("RGB").split()
    excess = (ImageChops.subtract(ImageChops.darker(red, blue), green) if magenta else
              ImageChops.subtract(green, ImageChops.lighter(red, blue)))
    mask = excess.point(lambda pixel: 255 if pixel >= 54 else 0)
    surrounded = ImageOps.expand(mask, border=1, fill=255)
    ImageDraw.floodfill(surrounded, (0, 0), 127)
    connected = surrounded.crop((1, 1, mask.width + 1, mask.height + 1))
    keyed = connected.point(lambda pixel: 255 if pixel == 127 else 0)
    if keyed.histogram()[255] < mask.width * mask.height * 0.04:
        raise ValueError("没有找到与画布边缘相连的色幕背景")
    keyed = ImageChops.lighter(keyed, excess.point(lambda pixel: 255 if pixel >= 95 else 0))
    alpha = ImageChops.invert(keyed)
    # Despill only near the removed backdrop, including antialiased pixels.
    border = ImageChops.subtract(keyed.filter(ImageFilter.MaxFilter(5)), keyed)
    if magenta:
        cap = green.point(lambda pixel: min(255, pixel + 12))
        red = Image.composite(ImageChops.darker(red, cap), red, border)
        blue = Image.composite(ImageChops.darker(blue, cap), blue, border)
    else:
        cap = ImageChops.lighter(red, blue)
        green = Image.composite(ImageChops.darker(green, cap), green, border)
        green = ImageChops.darker(green, cap)
    result = Image.merge("RGBA", (red, green, blue, alpha))
    # 洋红分层图的天空常是半透明粉雾；不清 RGB 会在页面缩放时泛粉。
    return clear_transparent_rgb(result) if magenta else despill_green(result)


def fit_asset(source, spec, target):
    image = ImageOps.exif_transpose(source)
    size = (spec["w"], spec["h"])
    if spec.get("mode") != "alpha":
        return ImageOps.fit(image.convert("RGB"), size, Image.Resampling.LANCZOS)
    image = image.convert("RGBA")
    alpha = image.getchannel("A")
    opaque = sum(alpha.histogram()[250:]) / max(1, image.width * image.height)
    if opaque >= 0.99:
        # Qwen 编辑工作流会带回一张 alpha=250–255 的近乎不透明通道，
        # 不能只看 getextrema()==255，否则会跳过色幕抠图并把整图判成无主体。
        image = chroma_key(image, magenta=target.startswith("layer_"))
        refined = refine_matte(image, image.getchannel("A"))
        if refined is not None:
            image.putalpha(refined)
            image = despill_green(image)
    alpha = image.getchannel("A")
    histogram = alpha.histogram()
    pixel_count = image.width * image.height
    if sum(histogram[:32]) < pixel_count * 0.04 or sum(histogram[224:]) < pixel_count * 0.02:
        raise ValueError("透明图层需要可用的主体和背景，请调整内容后重试")
    if target.startswith("layer_"):
        return ImageOps.fit(image, size, Image.Resampling.LANCZOS)
    return ImageOps.pad(image, size, Image.Resampling.LANCZOS, color=(0, 0, 0, 0))
