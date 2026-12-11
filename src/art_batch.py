"""先生成所需的画面设定，再切换到 ComfyUI 渲染整批图片。"""
import threading
import time
from concurrent.futures import Future, TimeoutError
from contextlib import contextmanager, nullcontext

import art_pipeline
import comfy_service
import model_service
import visual_spec
from art_pipeline import ArtCancelled, ArtError


def check_cancelled(cancelled):
    if cancelled():
        raise ArtCancelled()


@contextmanager
def text_session(profile, cancelled, *, cpu_only):
    pid = model_service.owned_pid()
    if cpu_only and pid:
        model_service.stop_owned(pid)
        pid = None
    if not pid:
        if model_service.is_up():
            # 上一轮遗留或手动启动的常驻服务：本任务持有加工锁，直接收掉再按本批次
            # 口径重起，避免"文本端口被占用"把生图整条链路卡死。
            model_service.stop()
            if model_service.is_up():
                raise ArtError("文本模型未能停止，请手动关闭后重试。")
        started = model_service.start(profile, context=16384 if cpu_only else 32768, cpu_only=cpu_only)
        pid = model_service.owned_pid()
        if not started.get("ok") or not pid:
            raise ArtError("本地文本模型启动失败，请查看记录/server.log。")
    try:
        deadline = time.monotonic() + model_service.READY_TIMEOUT_SEC
        while time.monotonic() < deadline:
            check_cancelled(cancelled)
            if model_service.owned_pid() != pid:
                raise ArtError("本地文本模型已退出，请查看记录/server.log。")
            if model_service.is_up(timeout=0.5):
                break
            time.sleep(0.3)
        else:
            raise ArtError("本地文本模型加载超时，请查看记录/server.log。")
        if model_service.running_model_name() != profile:
            raise ArtError("当前文本模型与批次所用档位不一致，请按当前模型配置重新启动。")
        yield
    finally:
        model_service.stop_owned(pid)


def generate_visual(args, cancelled):
    # HTTP 等待可中断，只有队列线程能保存结果。退出文本阶段会结束已托管的推理进程。
    result = Future()

    def request():
        try:
            result.set_result(visual_spec.generate(*args))
        except Exception as error:
            result.set_exception(error)

    threading.Thread(target=request, name="visual-spec", daemon=True).start()
    while True:
        check_cancelled(cancelled)
        try:
            return result.result(timeout=0.25)
        except TimeoutError:
            if result.done():
                raise


def scope_key(settings, image):
    return settings["targets"][image["target"]]["scope"], art_pipeline.subject_of(image)


def generate(book, plan, *, step, cancelled, assets):
    settings = art_pipeline.load_settings()
    check_cancelled(cancelled)
    image_profile = art_pipeline.profiles(settings).get(plan[0]["profile"])
    if not image_profile:
        raise ArtError("所选图片模型档已不可用，请重新提交。")
    api_profile = bool(image_profile.get("provider"))
    client = art_pipeline.client_for(settings, image_profile)
    profile = model_service.running_model_name() or model_service.effective_model()
    people = art_pipeline.characters(book)
    path, index = visual_spec.load(book)
    revisions, missing = {}, {}
    for image in plan:
        scope, subject = key = scope_key(settings, image)
        if key in revisions:
            continue
        person = people.get(subject) if scope == "character" else None
        revision, source = visual_spec.inputs(book, scope, subject, profile, person)
        revisions[key] = revision
        if revision not in index["versions"]:
            missing[key] = (book, scope, subject, profile, person, revision, source)

    total = len(missing) + len(plan)
    count = 0
    if missing:
        # 已有的 ComfyUI 可能保留图片权重，CPU 文本推理可以交接给它的空闲队列。
        if api_profile:
            existing_comfy = False
        else:
            try:
                busy = client.busy(timeout=0.5)
            except ArtError:
                existing_comfy = False
            else:
                if busy:
                    raise ArtError("ComfyUI 正在处理其他任务，请等它空闲后重试。")
                existing_comfy = True
        step(1, total, "启动本地文本模型" + ("（CPU）" if existing_comfy else ""))
        with text_session(profile, cancelled, cpu_only=existing_comfy):
            for (_, subject), args in missing.items():
                step(count + 1, total, "正在生成画面设定 · " + (subject or book))
                try:
                    visual = generate_visual(args, cancelled)
                except RuntimeError as error:
                    raise ArtError("本地模型未能生成画面设定，请查看记录/server.log。") from error
                check_cancelled(cancelled)
                visual_spec.save(path, index, visual)
                count += 1
    else:
        pid = model_service.owned_pid()
        if pid:
            model_service.stop_owned(pid)
    check_cancelled(cancelled)
    if model_service.is_up():
        # 生图要独占显卡：这里主动收掉文本服务，而不是让用户回加工中心手动停。
        model_service.stop()
        if model_service.is_up():
            raise ArtError("文本模型未能停止，请释放显存后重试。")

    completed = {}
    step(count + 1, total, "准备 API 生图" if api_profile else "准备 ComfyUI")
    render_scope = nullcontext() if api_profile else comfy_service.session(client, cancelled)
    with render_scope:
        for image in plan:
            check_cancelled(cancelled)
            target = image["target"]
            key = scope_key(settings, image)
            subject = key[1]
            ref_target = settings["targets"][target]["reference"]
            ref_subject = subject if ref_target == "portrait" else ""
            reference = completed.get((ref_target, ref_subject))
            try:
                asset = art_pipeline.generate(
                    book, image, settings=settings, visual=index["versions"][revisions[key]],
                    reference_asset=reference, cancelled=cancelled,
                    step=lambda _, note: step(count + 1, total, f"{note} · {subject}" if subject else note))
            except (ArtError, ValueError) as error:
                raise ArtError(f"{subject or book} · {settings['targets'][target]['label']}：{error}") from error
            completed[target, subject] = asset
            assets.append(asset)
            count += 1
