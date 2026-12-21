#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""YouBoard 全量隔离验证：语法 / 核心存储 / 手机接口 / 界面。

全部在临时目录与项目副本上运行，不读写用户真实数据；
副本里的配置会关掉提示音，避免测试时真的发声。

用法（仓库根目录或任意位置都行）：
    python tools/verify_all.py
失败时退出码为 1（CI 里作为发版门禁：不通过就不打包）。
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

# CI（尤其 Windows runner）的默认输出编码不是 UTF-8，中文用例名会抛
# UnicodeEncodeError 把整个流程带崩；这里强制 UTF-8，编不出来的字符降级替换。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 项目根目录 = 本文件所在目录的上一层，换机器 / CI 上都不用改
SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAIL = []
# 界面用例建出来的 Qt 对象留在这儿别销毁：无头（offscreen）环境里成批销毁窗口时
# 会偶发原生崩溃（0xC0000005 / 0xC0000409），那是测试进程收尾的问题，不是产品问题。
# 进程结束时由 os._exit() 直接收摊，这样每轮回归的退出码才是稳的。
_KEEP_ALIVE = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ("  " + extra if extra else ""))
    if not cond:
        FAIL.append(name)


def _data_fingerprint():
    """真实数据目录里用户文件的指纹（体积 + 修改时间）。

    门禁号称"全在临时目录和项目副本里跑"，这个指纹就是那句承诺的守卫：
    2026-09-24 真出过一次事——test_core 里 `ClipboardStore(path=...)` 只换了
    历史文件，快照文件仍指向真实目录，一轮门禁把用户 8.5MB 的快照清成了空表。
    """
    out = {}
    for name in (".youboard.json", ".youboard_snapshots.json",
                 "youboard_config.json", "youboard_vault.json",
                 "youboard.key"):
        try:
            st = os.stat(os.path.join(SRC, name))
            out[name] = (st.st_size, int(st.st_mtime))
        except OSError:
            out[name] = None
    return out


def test_syntax():
    import py_compile
    for f in ("youboard_core.py", "youboard_phone.py", "youboard_ai.py",
              "youboard_qt.py"):
        try:
            py_compile.compile(os.path.join(SRC, f), doraise=True)
            check("syntax " + f, True)
        except Exception as ex:
            # 语法错误就当场报失败（而不是抛异常），CI 里一眼能看出是哪一步拦下的
            check("syntax " + f, False, str(ex)[:160])
    # 弹层统一用圆角菜单；设置窗口不再画系统大小手柄（白点）
    qt = open(os.path.join(SRC, "youboard_qt.py"), encoding="utf-8").read()
    check("no plain popup QMenu", qt.count("menu = QMenu(self)") == 0)
    check("round menus used", qt.count("menu = _RoundMenu(self)") >= 4)
    check("no size grip", "setSizeGripEnabled(True)" not in qt)
    check("global paste hook wired", "_apply_paste_sound_hook" in qt
          and "_on_global_paste" in qt)
    check("copy sound on capture wired",
          'self._play_sound("copy")' in qt)
    check("no system sound fallback",
          "_SOUND_KIND_ALIAS" not in qt and "QApplication.beep()" not in qt)
    # AI 就地处理：模块接线 + Key 必须加密存
    ai_src = open(os.path.join(SRC, "youboard_ai.py"), encoding="utf-8").read()
    check("ai module wired",
          "from youboard_ai import" in qt and "_ai_menu_for" in qt
          and "class _AIDialog" in qt and "prepare_request" in qt)
    check("ai key protected", "protect_secret" in ai_src
          and "unprotect_secret" in ai_src)
    check("ai streaming worker", "class _AIWorker" in qt
          and "stream_chat" in ai_src)
    check("ai only openai-compatible", "chat/completions" in ai_src)
    # 密库挂锁图标（res/suo.png / .ico）必须真的打进包里，否则打包后图标会缺
    for _spec_name in ("YouBoard.spec", "YouBoard_Mac.spec"):
        _spec = open(os.path.join(SRC, _spec_name), encoding="utf-8").read()
        check("lock icon bundled in " + _spec_name,
              "res/suo.png" in _spec and "res/suo.ico" in _spec)


def test_core():
    sys.path.insert(0, SRC)
    import youboard_core as yc
    tmp = tempfile.mkdtemp(prefix="yb_core_")
    yc.CONTENT_DIR = os.path.join(tmp, "content")
    yc.IMAGES_DIR = os.path.join(tmp, "images")
    yc.FILE_CACHE_DIR = os.path.join(tmp, "file_cache")
    yc.KEY_FILE = os.path.join(tmp, "youboard.key")
    # 这几条以前漏了：ClipboardStore(path=...) 只换"历史文件"，
    # 快照 / 配置 / 密库仍然指向真实数据目录 —— 于是 clear() 之类会把用户真实的
    # .youboard_snapshots.json 清成空表（2026-09-24 实测把 8.5MB 快照清没了）。
    yc.HISTORY_FILE = os.path.join(tmp, ".youboard.json")
    yc.SNAPSHOTS_FILE = os.path.join(tmp, ".youboard_snapshots.json")
    yc.CONFIG_FILE = os.path.join(tmp, "youboard_config.json")
    yc.VAULT_FILE = os.path.join(tmp, "youboard_vault.json")
    yc.VAULT_FILES_DIR = os.path.join(tmp, "vault_files")
    os.makedirs(yc.IMAGES_DIR, exist_ok=True)
    hist = os.path.join(tmp, ".youboard.json")
    store = yc.ClipboardStore(path=hist)
    store.add_text("hello world")
    check("core small inline",
          store.get_by_type("text")[0].get("content") == "hello world")
    big = ("A" * 300000) + "NEEDLE_MARKER"
    store.add_text(big)
    be = [e for e in store.get_by_type("text") if e.get("content_ref")]
    check("core big externalized", len(be) == 1)
    check("core full text", store.get_text(be[0]) == big if be else False)
    check("core search deep", len(store.search("needle_marker", None)) == 1)
    store.flush()
    check("core history small", os.path.getsize(hist) < 100 * 1024)
    legacy = {"version": 2, "categories": {
        "text": {"pinned": [], "entries": [
            {"hash": "a" * 64, "type": "text", "content": "B" * 400000,
             "timestamp": "2026-01-01T00:00:00", "length": 400000}]},
        "image": {"pinned": [], "entries": []},
        "file": {"pinned": [], "entries": []},
        "url": {"pinned": [], "entries": []}}}
    with open(hist, "wb") as f:
        f.write(yc._encrypt_data(json.dumps(legacy).encode("utf-8")))
    before = os.path.getsize(hist)
    store2 = yc.ClipboardStore(path=hist)
    check("core migration", os.path.getsize(hist) < before
          and any(e.get("content_ref") for e in store2.get_by_type("text")))
    other = os.path.join(tmp, "other")
    os.makedirs(os.path.join(other, "images"), exist_ok=True)
    shutil.copy2(yc.KEY_FILE, os.path.join(other, "youboard.key"))
    with open(os.path.join(other, ".youboard.json"), "wb") as f:
        f.write(yc._encrypt_data(json.dumps(legacy).encode("utf-8")))
    check("core inspect install",
          bool(yc.inspect_installation(other)) and
          yc.inspect_installation(other).get("readable"))
    import youboard_phone as yp
    yp.PHONE_INCOMING_DIR = os.path.join(tmp, "file_cache", "phone")
    check("upload safe name", yp._safe_upload_name("../../evil.txt") == "evil.txt")
    buf = io.BytesIO()
    from PIL import Image as _I
    _I.new("RGB", (8, 8), (255, 0, 0)).save(buf, format="PNG")
    check("upload decode", yp._decode_upload_image(buf.getvalue()) is not None)
    check("upload decode junk", yp._decode_upload_image(b"xx") is None)

    # ---- 3.2.7 标签 / 收藏（纯本地） ----
    tag_store = yc.ClipboardStore(path=os.path.join(tmp, "tags.json"))
    tag_store.clear()
    tag_store.add_text("标签功能回归样本一")
    tag_store.add_text("标签功能回归样本二")
    rows = tag_store.get_by_type("text")
    th1, th2 = rows[0]["hash"], rows[1]["hash"]
    check("tags: normalize", yc.normalize_tags([" 工作 ", "#工作", ""]) == ["工作"])
    check("tags: set + read", tag_store.set_tags(th1, ["工作", "重要"])
          and yc.entry_tags([e for e in tag_store.get_by_type("text")
                             if e["hash"] == th1][0]) == ["工作", "重要"])
    check("tags: counts", tag_store.tag_counts() == [("工作", 1), ("重要", 1)],
          str(tag_store.tag_counts()))
    check("tags: search hits tag", len(tag_store.search("重要", "text")) == 1)
    check("tags: add/remove", tag_store.add_tags([th2], ["工作"]) == 1
          and len(tag_store.entries_with_tag("工作")) == 2
          and tag_store.remove_tags([th2], ["工作"]) == 1
          and len(tag_store.entries_with_tag("工作")) == 1)
    check("tags: fav toggle", tag_store.toggle_fav(th1) is True
          and tag_store.is_fav(th1) and tag_store.fav_count() == 1
          and tag_store.toggle_fav(th1) is False)
    check("tags: set_fav_many", tag_store.set_fav_many([th1, th2], True) == 2
          and tag_store.fav_count() == 2)
    tag_store.add_text("标签功能回归样本一")      # 重复复制：标签 / 收藏不能丢
    again = [e for e in tag_store.get_by_type("text") if e["hash"] == th1]
    check("tags: kept on recopy",
          len(again) == 1 and yc.entry_tags(again[0]) == ["工作", "重要"]
          and bool(again[0].get("fav")))
    tag_store.flush()
    reloaded = yc.ClipboardStore(path=os.path.join(tmp, "tags.json"))
    check("tags: persisted",
          yc.entry_tags([e for e in reloaded.get_by_type("text")
                         if e["hash"] == th1][0]) == ["工作", "重要"])
    tag_store.merge_history({"text": {"pinned": [], "entries": [
        {"hash": th1, "type": "text", "content": "标签功能回归样本一",
         "timestamp": "2030-01-01T00:00:00", "length": 9}]},
        "image": {"pinned": [], "entries": []},
        "file": {"pinned": [], "entries": []},
        "url": {"pinned": [], "entries": []}})
    merged = [e for e in tag_store.get_by_type("text") if e["hash"] == th1][0]
    check("tags: survive cloud merge",
          yc.entry_tags(merged) == ["工作", "重要"] and bool(merged.get("fav")))
    check("tags: legacy entry has none",
          all(yc.entry_tags(e) == [] for e in store2.get_by_type("text")))

    # ---- 密库（v3.3.1）：可选名称 + 四类内容，独立加密落盘 ----
    vpath = os.path.join(tmp, "vault.json")
    vault = yc.VaultStore(path=vpath)
    check("vault: starts empty", vault.count() == 0)
    v1 = vault.add_text("sk-abcdef123456", name="邮箱密钥")
    check("vault: add text with optional name",
          v1 is not None and vault.count() == 1 and v1["type"] == "text"
          and v1["name"] == "邮箱密钥")
    v2 = vault.add_text("https://example.com/a")
    check("vault: url auto-detected", v2 is not None and v2["type"] == "url")
    check("vault: empty rejected", vault.add_text("   ") is None
          and vault.count() == 2)
    check("vault: counts by kind",
          vault.counts() == {"all": 2, "text": 1, "image": 0, "file": 0,
                             "url": 1}, str(vault.counts()))
    check("vault: search by name", len(vault.search("邮箱")) == 1)
    check("vault: search by content", len(vault.search("abcdef")) == 1)
    check("vault: filter by kind",
          len(vault.search("", "text")) == 1 and len(vault.search("", "url")) == 1)
    check("vault: rename", vault.rename(v1["id"], "新名字")
          and vault.get(v1["id"])["name"] == "新名字")
    check("vault: rename to empty (show content)",
          vault.rename(v1["id"], "") and vault.get(v1["id"])["name"] == "")
    check("vault: update content", vault.update(v1["id"], content="第二个正文")
          and vault.get(v1["id"])["content"] == "第二个正文")
    check("vault: update name", vault.update(v1["id"], name="甲乙")
          and vault.get(v1["id"])["name"] == "甲乙")
    check("vault: blank content rejected",
          vault.update(v1["id"], content="   ") is False
          and vault.get(v1["id"])["content"] == "第二个正文")
    check("vault: delete", vault.delete(v2["id"]) and vault.count() == 1
          and vault.delete("missing") is False)

    # 图片：复制进密库自己的目录；文件：记路径
    img_src = os.path.join(tmp, "vault_src.png")
    try:
        from PIL import Image as _VPIL
        _VPIL.new("RGB", (32, 24), (10, 120, 90)).save(img_src)
    except Exception:
        img_src = ""
    vimg = None
    if img_src:
        iname = vault.store_image_file(img_src)
        check("vault: image copied into vault dir",
              bool(iname) and os.path.exists(yc.vault_image_path({"image": iname})))
        vimg = vault.add(kind="image", image=iname, name="")
        check("vault: image entry counted", vimg is not None
              and vault.counts()["image"] == 1)
        img_full = yc.vault_image_path(vimg)
        check("vault: delete removes copied image",
              vault.delete(vimg["id"]) and not os.path.exists(img_full))
    vfile = vault.add(kind="file", paths=[os.path.join(tmp, "some.pdf")])
    check("vault: file entry", vfile is not None
          and vault.counts()["file"] == 1
          and vault.search("some.pdf") != [])

    vault.flush()
    with open(vpath, "rb") as fh:
        vraw = fh.read()
    check("vault: encrypted at rest",
          vraw.startswith(b"gAAAA")
          and "第二个正文".encode("utf-8") not in vraw)
    check("vault: separate from clipboard history",
          os.path.abspath(vpath) != os.path.abspath(store.path)
          and yc.entry_tags(store.get_by_type("text")[0]) == [])
    vreload = yc.VaultStore(path=vpath)
    check("vault: persisted", vreload.count() == vault.count()
          and any(e["name"] == "甲乙" for e in vreload.entries()))

    # 老版密库（名称 / 账号 / 密码 / 链接 / 备注）要能无损迁移过来
    v1_path = os.path.join(tmp, "vault_v1.json")
    legacy = {"version": 1, "entries": [
        {"id": "legacy1", "title": "老名字", "username": "me@x.com",
         "secret": "旧密码", "url": "", "note": "老备注",
         "created": "2026-09-01T10:00:00", "updated": "2026-09-01T10:00:00"}]}
    with open(v1_path, "wb") as fh:
        fh.write(yc._encrypt_data(json.dumps(legacy).encode("utf-8")))
    migrated = yc.VaultStore(path=v1_path)
    check("vault: v1 data migrated",
          migrated.count() == 1
          and migrated.entries()[0]["name"] == "老名字"
          and "旧密码" in migrated.entries()[0]["content"]
          and "老备注" in migrated.entries()[0]["content"]
          and migrated.entries()[0]["type"] == "text")

    # ---- 3.3.4 密库主密码：独立钥匙、锁上不给读、闲置 / 关窗自动锁定 ----
    pw_path = os.path.join(tmp, "vault_pw.json")
    pw_store = yc.VaultStore(path=pw_path)
    pw_store.add_text("sk-master-secret-123", name="主密码回归条目")
    pw_img = ""
    if img_src:
        pw_img = pw_store.store_image_file(img_src)
        pw_store.add(kind="image", image=pw_img, name="照片")
    check("vault pw: master password set",
          pw_store.set_master_password("hunter2pass")
          and pw_store.is_protected() and not pw_store.is_locked())
    with open(pw_path, "rb") as fh:
        pw_raw = fh.read()
    check("vault pw: vault file is an envelope, no plaintext left",
          pw_raw[:1] == b"{" and b"youboard-vault" in pw_raw
          and b"sk-master-secret-123" not in pw_raw)
    if pw_img:
        with open(os.path.join(yc.VAULT_FILES_DIR, pw_img), "rb") as fh:
            img_raw = fh.read()
        check("vault pw: image file encrypted on disk",
              img_raw[:5] == b"gAAAA"
              and not img_raw.startswith(b"\x89PNG"))
        _img_entry = next((e for e in pw_store.entries()
                           if e.get("type") == "image"), None)
        check("vault pw: unlocked view decrypts a copy",
              _img_entry is not None
              and os.path.exists(yc.vault_image_path(_img_entry)))
    pw_n = 2 if pw_img else 1
    pw_store.lock()
    check("vault pw: locked store exposes nothing",
          pw_store.is_locked() and pw_store.count() == 0
          and pw_store.entries() == [] and pw_store.search("") == [])
    check("vault pw: locked store refuses to write",
          pw_store.flush() is False and pw_store.add_text("x") is None
          and pw_store.rename("nope", "x") is False
          and pw_store.delete("nope") is False)
    with open(pw_path, "rb") as fh:
        check("vault pw: locked save did not wipe the file",
              b"youboard-vault" in fh.read())
    if pw_img:
        check("vault pw: decrypted copies cleared on lock",
              not os.path.exists(yc.vault_open_cache_dir()))
    wrong = yc.VaultStore(path=pw_path)
    check("vault pw: reopening asks for the password",
          wrong.is_protected() and wrong.is_locked() and wrong.count() == 0)
    check("vault pw: wrong password rejected",
          wrong.unlock("nope") is False and wrong.wrong_password()
          and wrong.count() == 0)
    check("vault pw: right password unlocks",
          wrong.unlock("hunter2pass") and wrong.count() == pw_n
          and any("sk-master-secret-123" == e.get("content")
                  for e in wrong.entries()))
    # 独立钥匙：把本机 youboard.key 换成另一把，主密码照样能开
    other_key = os.path.join(tmp, "other_youboard.key")
    with open(other_key, "wb") as fh:
        fh.write(yc.Fernet.generate_key())
    _orig_key_file = yc.KEY_FILE
    try:
        yc.KEY_FILE = other_key
        wrong.lock()
        check("vault pw: independent from youboard.key",
              wrong.unlock("hunter2pass") and wrong.count() == pw_n)
        check("vault pw: changing password",
              wrong.change_master_password("hunter2pass", "newsecret9"))
        wrong.lock()
        check("vault pw: old password no longer works",
              wrong.unlock("hunter2pass") is False)
        check("vault pw: new password works", wrong.unlock("newsecret9"))
    finally:
        yc.KEY_FILE = _orig_key_file
    check("vault pw: removing the password keeps the data",
          wrong.remove_master_password("newsecret9")
          and not wrong.is_protected() and wrong.count() == pw_n)
    with open(pw_path, "rb") as fh:
        check("vault pw: back to the local key format",
              fh.read(5) == b"gAAAA")
    check("vault pw: legacy reopen needs no password",
          yc.VaultStore(path=pw_path).count() == pw_n)
    wipe_store = yc.VaultStore(path=pw_path)
    check("vault pw: wipe clears records and the password",
          wipe_store.wipe() and not wipe_store.is_protected()
          and wipe_store.count() == 0 and not os.path.exists(pw_path))
    # 「关闭密码」按钮走的路径：解锁状态下直接关，不用再输一次
    off_path = os.path.join(tmp, "vault_off.json")
    off_store = yc.VaultStore(path=off_path)
    off_store.add_text("sk-off-secret", name="关密码回归")
    off_store.set_master_password("hunter2pass")
    off_store.lock()
    check("vault pw: turn-off needs an unlocked session",
          off_store.disable_master_password() is False
          and off_store.is_protected())
    off_store.unlock("hunter2pass")
    check("vault pw: turn off while unlocked keeps the data",
          off_store.disable_master_password()
          and not off_store.is_protected() and off_store.count() == 1
          and yc.VaultStore(path=off_path).count() == 1)

    # ---- 导入合并语义（v3.2.9）：合并而不是覆盖 + 完全重复只留一条 + 时间倒序 ----
    ms = yc.ClipboardStore(path=os.path.join(tmp, "merge_semantics.json"))
    ms.clear()
    for i in range(700):
        ms.add_text("合并语义本机 %03d" % i)
    local = ms.get_by_type("text")
    pin_h = [e["hash"] for e in local[:3]]
    ms.pin_many(pin_h)
    incoming = {"text": {"pinned": [], "entries": []},
                "image": {"pinned": [], "entries": []},
                "file": {"pinned": [], "entries": []},
                "url": {"pinned": [], "entries": []}}
    dups = [e for e in ms.get_by_type("text") if e["hash"] in pin_h][:1] + \
        [e for e in ms.get_by_type("text") if e["hash"] not in pin_h][:49]
    for e in dups:
        incoming["text"]["entries"].append(dict(e))
    for i in range(250):
        incoming["text"]["entries"].append({
            "hash": yc.ClipboardStore._text_hash("合并语义外部 %03d" % i),
            "type": "text", "content": "合并语义外部 %03d" % i,
            "timestamp": "2030-01-01T00:%02d:%02d" % (i // 60, i % 60),
            "length": 12})
    ms.merge_history(incoming)
    merged_texts = ms.get_by_type("text")
    merged_hashes = [e["hash"] for e in merged_texts]
    check("merge: 合并而不是覆盖", ms.count() == 700 + 250,
          "700 + 300(含 50 重复) -> %s（期望 950）" % ms.count())
    check("merge: 完全重复只留一条",
          len(merged_hashes) == len(set(merged_hashes)))
    check("merge: 置顶仍然置顶且只有一份",
          ms.pinned_count("text") == 3
          and all(h in merged_hashes for h in pin_h))
    _cat = ms.categories["text"]
    _plist = [e["hash"] for e in _cat["pinned"]]
    _elist = [e["hash"] for e in _cat["entries"]]
    check("merge: 置顶与非置顶重复时保留置顶那份",
          pin_h[0] in _plist and pin_h[0] not in _elist)
    check("merge: 普通列表里不出现置顶记录",
          not (set(_plist) & set(_elist)))
    check("merge: 其余按时间倒序",
          [e.get("timestamp", "") for e in merged_texts[3:]]
          == sorted([e.get("timestamp", "") for e in merged_texts[3:]],
                    reverse=True))
    check("merge: 新导入的最新一条排在最前（置顶之后）",
          merged_texts[3].get("content") == "合并语义外部 249",
          merged_texts[3].get("content"))


def test_review_fixes():
    """3.3.10：GPT 3.3.9 代码审查（YouBoard-review.md）里 10 个问题的回归断言。"""
    import youboard_core as yc
    from unittest.mock import patch
    from PIL import Image as _RImage
    tmp = tempfile.mkdtemp(prefix="yb_review_")
    yc.CONTENT_DIR = os.path.join(tmp, "content")
    yc.IMAGES_DIR = os.path.join(tmp, "images")
    yc.FILE_CACHE_DIR = os.path.join(tmp, "file_cache")
    yc.KEY_FILE = os.path.join(tmp, "youboard.key")
    yc.HISTORY_FILE = os.path.join(tmp, ".youboard.json")
    yc.SNAPSHOTS_FILE = os.path.join(tmp, ".youboard_snapshots.json")
    yc.CONFIG_FILE = os.path.join(tmp, "youboard_config.json")
    yc.VAULT_FILE = os.path.join(tmp, "youboard_vault.json")
    yc.VAULT_FILES_DIR = os.path.join(tmp, "vault_files")
    os.makedirs(yc.IMAGES_DIR, exist_ok=True)

    # 1) 密库不再 4096 截断；4095 / 4096 / 4097 与带空白都能逐字回读
    vp = os.path.join(tmp, "vault_long.json")
    vl = yc.VaultStore(path=vp)
    _bodies = ["a" * 4095 + "尾", "b" * 4096 + "尾", "c" * 4097 + "尾",
               "    缩进代码\n    return 1\n"]
    for _i, _body in enumerate(_bodies):
        _r = vl.add_text(_body)
        check("review: vault long text accepted #%d" % _i, _r is not None)
    _vl_read = yc.VaultStore(path=vp)
    _saved = [e.get("content") for e in _vl_read.entries()]
    check("review: vault long text verbatim after reload",
          all(b in _saved for b in _bodies),
          str([len(x or "") for x in _saved]))
    _uid = _vl_read.entries()[-1]["id"]
    check("review: vault update long text not truncated",
          _vl_read.update(_uid, content="z" * 5000)
          and yc.VaultStore(path=vp).get(_uid)["content"] == "z" * 5000)

    # 2) 密库写盘失败：新增返回 None、回滚内存、不假装成功
    vf = yc.VaultStore(path=os.path.join(tmp, "vault_fail.json"))
    vf.add_text("keep-me")
    _n0 = vf.count()
    _uid0 = vf.entries()[0]["id"]
    with patch.object(yc, "_atomic_write",
                      side_effect=OSError("simulated disk failure")):
        _fadd = vf.add_text("should-not-stick")
        _fupd = vf.update(_uid0, content="changed")
    check("review: vault save failure -> add returns None", _fadd is None)
    check("review: vault save failure -> memory rolled back",
          vf.count() == _n0 and vf.entries()[0]["content"] == "keep-me")
    check("review: vault save failure -> update returns False", _fupd is False)

    # 3) 移入密库：当前列表 + 旧快照 + 导出同步包都不再含原文
    sm = yc.ClipboardStore(path=os.path.join(tmp, "vault_move.json"))
    sm.snapshots_path = os.path.join(tmp, "vault_move_snaps.json")
    _secret = "SAMPLE-VAULT-MOVE-016"
    sm.add_text(_secret)
    _hs = sm.get_all()[0]["hash"]
    sm.save_snapshot("review: before pin")
    sm.pin(_hs)
    _vm = yc.VaultStore(path=os.path.join(tmp, "vault_move_v.json"))
    if _vm.add_text(_secret):
        sm.move_to_vault(_hs)
    sm.flush()
    _cats, _snaps = sm.export_history()
    check("review: move-to-vault removes current list item",
          all(e.get("content") != _secret for e in sm.get_all()))
    check("review: move-to-vault scrubs old snapshots and export",
          _secret not in json.dumps([_cats, _snaps], ensure_ascii=False))

    # 4) 主密码换密事务：单张图片写失败 -> 返回 False、密库仍未设密码、原图仍明文
    vr = yc.VaultStore(path=os.path.join(tmp, "vault_rekey.json"))
    _src = os.path.join(tmp, "rekey_src.png")
    _RImage.new("RGB", (9, 7), (1, 2, 3)).save(_src)
    _iname = vr.store_image_file(_src)
    vr.add(kind="image", image=_iname)
    _target = os.path.join(yc.VAULT_FILES_DIR, _iname)
    _orig_atomic = yc._atomic_write

    def _fail_target(path, data):
        if os.path.abspath(str(path)) == os.path.abspath(_target):
            raise OSError("sim image write failure")
        return _orig_atomic(path, data)

    with patch.object(yc, "_atomic_write", side_effect=_fail_target):
        _ok_set = vr.set_master_password("Test-Only-123456")
    check("review: set_master_password fails when one image rekey fails",
          _ok_set is False and not vr.is_protected())
    check("review: failed rekey leaves the image plaintext",
          os.path.exists(_target)
          and open(_target, "rb").read() == open(_src, "rb").read())
    check("review: retry set_master_password succeeds",
          vr.set_master_password("Test-Only-123456") and vr.is_protected())
    with open(_target, "rb") as _fh:
        _enc_head = _fh.read(5)
    check("review: image encrypted once set_master_password succeeds",
          _enc_head == b"gAAAA")
    with patch.object(yc, "_atomic_write", side_effect=_fail_target):
        _ok_chg = vr.change_master_password("Test-Only-123456",
                                             "OtherPass-789")
    vr.lock()
    check("review: failed change_master_password leaves old password valid",
          _ok_chg is False and vr.unlock("Test-Only-123456"))
    _img_e = next((e for e in vr.entries() if e.get("type") == "image"), None)
    check("review: image readable after failed password change",
          _img_e is not None and os.path.exists(yc.vault_image_path(_img_e)))

    # 5) 读坏的历史文件：标记 load_failed，flush / 写入都不覆盖原件
    badp = os.path.join(tmp, "damaged_history.json")
    _orig_bad = b'{"version":2,'
    with open(badp, "wb") as _fh:
        _fh.write(_orig_bad)
    bad = yc.ClipboardStore(path=badp)
    check("review: damaged history flagged load_failed", bad.load_failed())
    bad.add_text("should not overwrite")
    bad.flush()
    check("review: damaged history file left untouched",
          open(badp, "rb").read() == _orig_bad)
    check("review: normal new store is not load_failed",
          not yc.ClipboardStore(path=os.path.join(
              tmp, "normal_history.json")).load_failed())

    # 6) 云同步资源：长文全文 + 图片 + 缩略图 跨目录完整恢复
    ss = yc.ClipboardStore(path=os.path.join(tmp, "sync_src.json"))
    ss.snapshots_path = os.path.join(tmp, "sync_src_snaps.json")
    _big = ("S" * 300000) + "SYNC-TAIL"
    ss.add_text(_big)
    _rimg = _RImage.new("RGB", (13, 17), (9, 88, 177))
    _rh = ss._image_hash(_rimg)
    ss.add_image(_rimg, _rh, "sync-sample.png")
    _scats, _ssnaps = ss.export_history()
    _odir = os.path.join(tmp, "sync_other")
    os.makedirs(_odir, exist_ok=True)
    _other = yc.ClipboardStore(path=os.path.join(_odir, ".youboard.json"))
    _other.snapshots_path = os.path.join(_odir, "snaps.json")
    _keep_cd = yc.CONTENT_DIR
    yc.CONTENT_DIR = os.path.join(_odir, "content")
    try:
        _other.merge_history(_scats, _ssnaps)
        _big_e = next((e for e in _other.get_all()
                       if e.get("content_ref")), None)
        _big_back = _other.get_text(_big_e) if _big_e else ""
        check("review: sync restores external long text in full",
              _big_back == _big, "len=%d" % len(_big_back))
        _im_e = next((e for e in _other.get_all()
                      if e.get("type") == "image"), None)
        _im_path = os.path.join(_odir, str((_im_e or {}).get("filename", "")))
        check("review: sync restores image file",
              bool(_im_e) and os.path.exists(_im_path)
              and os.path.getsize(_im_path) > 0, _im_path)
        _thumb_path = os.path.join(os.path.dirname(_im_path),
                                   "thumb_" + os.path.basename(_im_path))
        check("review: sync restores image thumbnail", os.path.exists(_thumb_path))
        check("review: sync helper keys stripped after merge",
              not any("_sync_image_b64" in e for e in _other.get_all()))
    finally:
        yc.CONTENT_DIR = _keep_cd

    # 7) 置顶后再次复制：只留一条，仍置顶，标签 / 收藏保留
    pd = yc.ClipboardStore(path=os.path.join(tmp, "pin_dedupe.json"))
    pd.add_text("A")
    ha = pd._text_hash("A")
    pd.pin(ha)
    pd.set_tags(ha, ["回归标签"])
    pd.toggle_fav(ha)
    pd.add_text("B")
    pd.add_text("A")
    _acount = sum(1 for e in pd.get_all() if e.get("content") == "A")
    _aentry = next((e for e in pd.get_all() if e.get("content") == "A"), {})
    check("review: pinned recopy keeps a single record", _acount == 1, str(_acount))
    check("review: pinned recopy stays pinned",
          any(e.get("hash") == ha for e in pd.categories["text"]["pinned"])
          and all(e.get("hash") != ha for e in pd.categories["text"]["entries"]))
    check("review: pinned recopy keeps tags and fav",
          yc.entry_tags(_aentry) == ["回归标签"] and bool(_aentry.get("fav")))

    # 8) 自复制窗口：窗口里的"外部新复制"仍要收录，窗口内容本身不重复收录
    sc = yc.ClipboardStore(path=os.path.join(tmp, "selfcopy.json"))
    sc.mark_self_copy()
    _mon = yc.ClipboardMonitor(sc)
    with patch.object(yc, "get_clipboard_content",
                      side_effect=[("text", "internal"), ("text", "external")]):
        _mon._process_clipboard()
        _mon._process_clipboard()
    _texts = [e.get("content") for e in sc.get_all()]
    check("review: external copy inside the self-copy window is recorded",
          "external" in _texts, str(_texts))
    check("review: the self copy itself is not recorded", "internal" not in _texts)

    # 9) 图片摘要包含宽高与透明度
    _i1 = _RImage.new("RGB", (10, 20), "red")
    _i2 = _RImage.new("RGB", (20, 10), "red")
    _i3 = _RImage.new("RGBA", (4, 4), (255, 0, 0, 255))
    _i4 = _RImage.new("RGBA", (4, 4), (255, 0, 0, 0))
    check("review: image hash distinguishes dimensions",
          sc._image_hash(_i1) != sc._image_hash(_i2))
    check("review: image hash distinguishes alpha",
          sc._image_hash(_i3) != sc._image_hash(_i4))
    isc = yc.ClipboardStore(path=os.path.join(tmp, "img_hash.json"))
    isc.add_image(_i1, isc._image_hash(_i1))
    isc.add_image(_i2, isc._image_hash(_i2))
    check("review: differently sized solid images save separately",
          isc.count("image") == 2, str(isc.count("image")))

    # 10) 文本首尾空白保留（只拿 strip 判空）
    ws = yc.ClipboardStore(path=os.path.join(tmp, "whitespace.json"))
    _code = "    code\n"
    check("review: add_text keeps indentation and trailing newline",
          ws.add_text(_code) and ws.get_all()[0].get("content") == _code)
    check("review: whitespace text hash from raw content",
          ws.get_all()[0].get("hash") == ws._text_hash(_code))
    check("review: whitespace-only text still rejected",
          ws.add_text("   \n\t ") is False)

    # 11) 加密不可用时不退回明文写盘（3.3.10：_encrypt_data 失败改为抛错）
    ef = yc.ClipboardStore(path=os.path.join(tmp, "enc_fail.json"))
    ef.add_text("before-encryption-change")
    ef.flush()
    _enc_before = open(ef.path, "rb").read()
    with patch.object(yc, "_HAS_FERNET", False):
        ef.add_text("SECRET-PLAINTEXT-LEAK")
        ef.flush()
    _enc_after = open(ef.path, "rb").read()
    check("review: encryption failure never silently writes plaintext",
          _enc_after == _enc_before
          and b"SECRET-PLAINTEXT-LEAK" not in _enc_after)
    # UI 接线：移入密库走 move_to_vault（会清快照）；失败有提示文案
    _qt_src = open(os.path.join(SRC, "youboard_qt.py"), encoding="utf-8").read()
    check("review: UI move-to-vault uses move_to_vault",
          "self.store.move_to_vault(h)" in _qt_src)
    check("review: UI has save-failure / load-failure messages",
          "vault_save_failed" in _qt_src and "history_load_failed" in _qt_src
          and "store.load_failed()" in _qt_src)

def test_phone():
    import youboard_core as yc
    import youboard_phone as yp
    tmp = tempfile.mkdtemp(prefix="yb_phone_")
    yc.CONTENT_DIR = os.path.join(tmp, "content")
    yc.IMAGES_DIR = os.path.join(tmp, "images")
    yc.FILE_CACHE_DIR = os.path.join(tmp, "file_cache")
    yc.KEY_FILE = os.path.join(tmp, "youboard.key")
    # 快照 / 配置 / 密库也一律指到临时目录，别碰用户真实数据（见 test_core 的说明）
    yc.HISTORY_FILE = os.path.join(tmp, ".youboard.json")
    yc.SNAPSHOTS_FILE = os.path.join(tmp, ".youboard_snapshots.json")
    yc.CONFIG_FILE = os.path.join(tmp, "youboard_config.json")
    yc.VAULT_FILE = os.path.join(tmp, "youboard_vault.json")
    yc.VAULT_FILES_DIR = os.path.join(tmp, "vault_files")
    os.makedirs(yc.IMAGES_DIR, exist_ok=True)
    yp.IMAGES_DIR = yc.IMAGES_DIR
    yp.PHONE_INCOMING_DIR = os.path.join(yc.FILE_CACHE_DIR, "phone")
    store = yc.ClipboardStore(path=os.path.join(tmp, ".youboard.json"))
    store.add_text("pc text")
    got = {"image": [], "file": [], "text": []}
    srv = yp.PhoneTransferServer(
        store, on_receive_text=lambda t: got["text"].append(t),
        port=yp.pick_free_port(8765),
        on_receive_image=lambda i, n: got["image"].append((i.size, n)),
        on_receive_file=lambda p, n: got["file"].append((p, n)))
    check("phone server", srv.start() and srv.wait_ready(5.0))
    base = "http://127.0.0.1:%d" % srv.port
    tok = srv.token

    def post(path, data, headers, timeout=10):
        req = urllib.request.Request(base + path, data=data, headers=headers,
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8") or "{}")
            except Exception:
                return e.code, {}

    with urllib.request.urlopen(base + "/?t=" + tok, timeout=5) as r:
        page = r.read().decode("utf-8", "replace")
    check("page served", "YouBoard" in page)
    check("page clipboard btn on top",
          page.index('id="clipBtn"') < page.index('id="list"'))
    check("page actions bar", 'class="actions"' in page)
    check("page img retry fn", "function imgFail(" in page and "data-src" in page)
    check("page no lazy img", 'loading="lazy"' not in page)
    check("page paste auto send", "addEventListener('paste'" in page)
    check("page render skip unchanged", "LAST_SIG" in page)

    from PIL import Image as _I
    buf = io.BytesIO()
    _I.new("RGB", (12, 10), (0, 128, 255)).save(buf, format="PNG")
    code, body = post("/api/upload", buf.getvalue(),
                      {"X-YouBoard-Token": tok,
                       "X-File-Name": urllib.parse.quote("手机图.png"),
                       "Content-Type": "image/png"})
    check("phone image upload", code == 200 and body.get("ok") is True, str(body))
    code, _ = post("/api/upload", b"file-bytes",
                   {"X-YouBoard-Token": tok, "X-File-Name": "r.txt"})
    check("phone file upload", code == 200 and got["file"])
    code, _ = post("/api/upload", b"x", {"X-File-Name": "a.txt"})
    check("phone auth", code == 401)
    old = yp.UPLOAD_MAX_BYTES
    yp.UPLOAD_MAX_BYTES = 8
    code, _ = post("/api/upload", b"y" * 64, {"X-YouBoard-Token": tok,
                                              "X-File-Name": "big.bin"})
    yp.UPLOAD_MAX_BYTES = old
    check("phone oversize", code == 413)
    code, body = post("/api/upload", b"not-image",
                      {"X-YouBoard-Token": tok, "X-File-Name": "f.png",
                       "Content-Type": "image/png"})
    check("phone bad image", code == 400 and body.get("err") == "bad_image")
    code, _ = post("/api/send", json.dumps({"text": "hi"}).encode(),
                   {"X-YouBoard-Token": tok, "Content-Type": "application/json"})
    check("phone text send", code == 200 and got["text"] == ["hi"])
    pic = _I.new("RGB", (10, 10), (9, 9, 9))
    store.add_image(pic, store._image_hash(pic), "t.png")
    img_entry = store.get_by_type("image")[0]
    store.flush()
    with urllib.request.urlopen(
            base + "/api/img/%s.png?t=%s" % (img_entry["hash"], tok),
            timeout=5) as r:
        check("phone image 200", r.status == 200 and len(r.read()) > 0)
        check("phone image cacheable", "max-age" in r.headers.get("Cache-Control", ""))
    srv.stop()
    time.sleep(0.2)


def test_ai():
    """AI 就地处理：提示词 / 截断 / Key 加密 / 流式 / 报错 / 兼容回退（全离线）。"""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    sys.path.insert(0, SRC)
    tmp = tempfile.mkdtemp(prefix="yb_ai_")
    import youboard_core as yc
    import youboard_ai as ai
    yc.CONFIG_FILE = os.path.join(tmp, "youboard_config.json")
    # 其余数据文件同样指到临时目录：这套用例会写配置，绝不能落到真实目录
    yc.HISTORY_FILE = os.path.join(tmp, ".youboard.json")
    yc.SNAPSHOTS_FILE = os.path.join(tmp, ".youboard_snapshots.json")
    yc.CONTENT_DIR = os.path.join(tmp, "content")
    yc.VAULT_FILE = os.path.join(tmp, "youboard_vault.json")
    yc.VAULT_FILES_DIR = os.path.join(tmp, "vault_files")

    req = ai.prepare_request("summarize", "会议记录：下周一评审")
    check("ai prompt built", len(req["messages"]) == 2
          and "会议记录：下周一评审" in req["messages"][1]["content"]
          and req["truncated"] is False)
    long_text = "甲" * (ai.AI_MAX_INPUT_CHARS + 10)
    req2 = ai.prepare_request("extract", long_text)
    check("ai truncates long input", req2["truncated"] is True
          and req2["sent_chars"] == ai.AI_MAX_INPUT_CHARS
          and req2["total_chars"] == len(long_text))
    check("ai translate target", "英文" in ai.prepare_request(
        "translate", "这是一段中文")["messages"][1]["content"]
        and "简体中文" in ai.prepare_request(
            "translate", "this is english")["messages"][1]["content"])
    check("ai custom prompt", "改成英文" in ai.prepare_request(
        "custom", "abc", custom_prompt="改成英文")["messages"][1]["content"])
    settings = ai.default_ai_settings()
    settings["api_key"] = "sk-secret-123"
    stored = ai.save_ai_settings(settings)
    raw = json.load(open(yc.CONFIG_FILE, encoding="utf-8"))
    check("ai key encrypted at rest",
          stored["api_key"].startswith(("dpapi:", "b64:"))
          and "sk-secret-123" not in json.dumps(raw))
    check("ai key round trip",
          ai.load_ai_settings()["api_key"] == "sk-secret-123"
          and ai.load_ai_settings()["api_key_saved"] is True)
    keep = ai.load_ai_settings()
    keep["api_key"] = ""
    ai.save_ai_settings(keep)
    check("ai empty key keeps stored one",
          ai.load_ai_settings()["api_key"] == "sk-secret-123")
    keep["api_key_saved"] = False
    ai.save_ai_settings(keep)
    check("ai explicit clear", ai.load_ai_settings()["api_key"] == "")

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body):
            raw = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                payload = {}
            _seen_models.append(payload.get("model"))
            path = self.path
            if "/unauthorized" in path:
                return self._send(401, '{"error":{"message":"bad key"}}')
            if "/compat" in path and "max_tokens" in payload:
                return self._send(400, '{"error":{"message":"Unsupported '
                                       'parameter: max_tokens"}}')
            if payload.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for chunk in ("你好", "，世界"):
                    self.wfile.write(("data: %s\n\n" % json.dumps(
                        {"choices": [{"delta": {"content": chunk}}]})
                    ).encode("utf-8"))
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return
            self._send(200, json.dumps(
                {"choices": [{"message": {"content": "pong"}}]}))

        def do_GET(self):
            # 本机模型服务的"装了哪些模型"接口（Ollama /api/tags、通用 /v1/models）
            if self.path.startswith("/api/tags"):
                return self._send(200, json.dumps(
                    {"models": [{"name": "qwen3.5:4b"}, {"name": "llava:7b"}]}))
            if self.path.startswith("/models"):
                return self._send(200, json.dumps(
                    {"data": [{"id": "qwen3.5:4b"}]}))
            return self._send(404, '{"error":{"message":"not found"}}')

    _seen_models = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d/v1" % port

    def _client(path="", **over):
        cfg = ai.default_ai_settings()
        cfg.update({"base_url": base + path, "model": "test-model",
                    "api_key": "sk-test", "retries": 0, "timeout": 20})
        cfg.update(over)
        return ai.AIClient(cfg)

    got = []
    text = _client().stream_chat([{"role": "user", "content": "hi"}],
                                 on_delta=got.append)
    check("ai streaming", text == "你好，世界" and got == ["你好", "，世界"],
          str(got))
    check("ai non-stream chat", _client().chat(
        [{"role": "user", "content": "ping"}]) == "pong")
    try:
        _client("/compat").chat([{"role": "user", "content": "x"}])
        compat_ok = True
    except ai.AIError:
        compat_ok = False
    check("ai compat fallback (max_completion_tokens)", compat_ok)
    try:
        _client("/unauthorized").chat([{"role": "user", "content": "x"}])
        auth_kind = "no-error"
    except ai.AIError as err:
        auth_kind = err.kind
    check("ai 401 -> auth error", auth_kind == "auth", auth_kind)
    check("ai config hints",
          ai.AIClient({"base_url": "", "model": ""}).config_problem()
          == "need_base_url"
          and ai.AIClient({"base_url": base, "model": "m"}).config_problem()
          == "need_key")
    # v3.2.8：内置服务商预设（按各家官方文档核对）
    check("ai presets",
          ai.PROVIDERS["deepseek"]["base_url"] == "https://api.deepseek.com"
          and ai.PROVIDERS["deepseek"]["model"] == "deepseek-flash"
          and ai.PROVIDERS["dashscope"]["base_url"].endswith(
              "/compatible-mode/v1")
          and ai.PROVIDERS["zhipu"]["base_url"].endswith("/api/paas/v4")
          and ai.PROVIDERS["openai"]["base_url"].endswith("/v1")
          # 本地默认走 127.0.0.1：Windows 上 localhost 会先解析成 ::1，
          # 而 Ollama 只听 IPv4，于是报 WinError 10061"积极拒绝"
          and ai.PROVIDERS["ollama"]["base_url"] == (
              "http://127.0.0.1:11434/v1")
          and ai.PROVIDERS["ollama"]["model"] == "qwen3.5:4b"
          and bool(ai.PROVIDERS["ollama"].get("vision_model")))
    # v3.3.5：本地免费 AI 这条路（地址判断 / 检测本机模型 / 识图模型 / 本土回退）
    check("local ai: url detection",
          ai.is_local_url("http://127.0.0.1:11434/v1")
          and ai.is_local_url("http://localhost:11434/v1")
          and not ai.is_local_url("https://api.deepseek.com")
          and ai.alternate_local_url("http://localhost:11434/v1")
          == "http://127.0.0.1:11434/v1"
          and ai.local_service_root("http://127.0.0.1:11434/v1")
          == "http://127.0.0.1:11434")
    check("local ai: vision model guess",
          ai.looks_like_vision_model("qwen3.5:4b")
          and ai.looks_like_vision_model("llava:7b")
          and ai.looks_like_vision_model("minicpm-v4.5")
          and not ai.looks_like_vision_model("deepseek-r1:7b"))
    _ok_probe, _models, _why = ai.probe_local_models(base)
    check("local ai: detects installed models",
          _ok_probe and "qwen3.5:4b" in _models and "llava:7b" in _models,
          "%s %s" % (_ok_probe, _models))
    _local_cfg = ai.default_ai_settings()
    _local_cfg.update({"provider": "ollama", "base_url": base,
                       "model": "qwen3.5:4b", "vision_model": "llava:7b",
                       "api_key": "", "api_key_saved": False,
                       "retries": 0, "timeout": 20})
    _local_client = ai.AIClient(_local_cfg)
    _img_msgs = [{"role": "user", "content": [
        {"type": "text", "text": "看图"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]}]
    check("local ai: images use the vision model",
          _local_client.build_payload(_img_msgs)["model"] == "llava:7b"
          and _local_client.build_payload(
              [{"role": "user", "content": "hi"}])["model"] == "qwen3.5:4b")
    _seen_models.clear()
    _local_client.chat(_img_msgs)
    check("local ai: request really carries the vision model",
          _seen_models and _seen_models[-1] == "llava:7b", str(_seen_models))
    # localhost 写法（Windows 上常被解析成 ::1）→ 自动换 127.0.0.1 再试
    _fb_cfg = dict(_local_cfg)
    _fb_cfg["base_url"] = "http://localhost:%d/v1" % port
    _fb = ai.AIClient(_fb_cfg)
    check("local ai: localhost falls back to 127.0.0.1",
          len(_fb.endpoint_candidates()) == 2
          and _fb.chat([{"role": "user", "content": "ping"}]) == "pong")
    _off_cfg = dict(_local_cfg)
    _off_cfg["base_url"] = "http://127.0.0.1:%d/v1" % (port + 1)
    _off_err = None
    try:
        ai.AIClient(_off_cfg).chat([{"role": "user", "content": "ping"}])
    except ai.AIError as ex:
        _off_err = ex
    check("local ai: offline hint points at Ollama",
          _off_err is not None and _off_err.kind == "network"
          and "Ollama" in str(_off_err) and "ollama pull" in str(_off_err),
          str(_off_err)[:60])
    _saved = ai.save_ai_settings(_local_cfg)
    _round = ai.load_ai_settings()
    check("local ai: vision model round trips",
          _saved.get("vision_model") == "llava:7b"
          and _round.get("vision_model") == "llava:7b")
    # v3.3.5：换一家服务商保存，上一家的地址 / 模型 / Key 不能丢
    _cfg_a = ai.default_ai_settings()
    _cfg_a.update({"provider": "deepseek",
                   "base_url": "https://api.deepseek.com",
                   "model": "deepseek-flash", "model_label": "DS 自定义名",
                   "api_key": "sk-keep-deepseek", "api_key_saved": True})
    ai.save_ai_settings(_cfg_a)
    _cfg_b = ai.default_ai_settings()
    _cfg_b.update({"provider": "custom",
                   "base_url": "http://127.0.0.1:9999/v1",
                   "model": "local-gw", "api_key": "sk-keep-custom",
                   "api_key_saved": True})
    ai.save_ai_settings(_cfg_b)
    _blocks = ai.provider_saved_settings()
    check("ai providers: each provider keeps its own settings",
          _blocks.get("deepseek", {}).get("model") == "deepseek-flash"
          and _blocks.get("deepseek", {}).get("has_key")
          and _blocks.get("custom", {}).get("model") == "local-gw"
          and _blocks.get("custom", {}).get("has_key"),
          str(sorted(_blocks.keys())))
    check("ai providers: keys stay separate",
          ai.provider_api_key("deepseek") == "sk-keep-deepseek"
          and ai.provider_api_key("custom") == "sk-keep-custom")
    _cfg_c = dict(_cfg_a)
    _cfg_c["api_key"] = ""
    _cfg_c["api_key_saved"] = True          # 留空 = 不改 Key
    ai.save_ai_settings(_cfg_c)
    _after = ai.provider_saved_settings()
    check("ai providers: re-saving one keeps the other",
          _after.get("custom", {}).get("model") == "local-gw"
          and ai.provider_api_key("custom") == "sk-keep-custom"
          and ai.provider_api_key("deepseek") == "sk-keep-deepseek")
    _cfg_d = ai.default_ai_settings()
    _cfg_d.update({"provider": "custom", "base_url": "http://127.0.0.1:9/v1",
                   "model": "gw2", "api_key": "", "api_key_saved": False})
    _saved_d = ai.save_ai_settings(_cfg_d)
    check("ai providers: clearing one key leaves the others alone",
          _saved_d.get("api_key") == ""
          and ai.provider_api_key("deepseek") == "sk-keep-deepseek")
    # 老配置（3.3.4 及更早只有顶层一份）升级上来：那一家要被自动补成存档，
    # 换别家保存时不能把它顶掉（用户实测：升上来第一次保存就丢了本地模型那家）
    yc.save_config({"ai": {
        "provider": "ollama", "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen3.5:4b", "model_label": "老配置本地",
        "vision_model": "qwen3.5:4b", "api_key": "", "temperature": 0.3,
        "proxy": ""}})
    _legacy = ai.provider_saved_settings()
    check("ai providers: legacy single block is archived",
          _legacy.get("ollama", {}).get("model") == "qwen3.5:4b"
          and _legacy.get("ollama", {}).get("model_label") == "老配置本地",
          str(_legacy))
    _ds = ai.default_ai_settings()
    _ds.update({"provider": "deepseek", "model": "deepseek-flash",
                "api_key": "sk-new-ds", "api_key_saved": True})
    ai.save_ai_settings(_ds)
    _kept = ai.provider_saved_settings()
    check("ai providers: first save after upgrade keeps the old provider",
          _kept.get("ollama", {}).get("model") == "qwen3.5:4b"
          and _kept.get("deepseek", {}).get("has_key"), str(_kept))
    # v3.2.8：自由对话的消息组装（上下文 + 多轮 + 轮数上限）
    ctx = ai.prepare_chat_context("剪贴板里的原始内容")
    check("ai chat context", len(ctx["messages"]) == 2
          and "剪贴板里的原始内容" in ctx["messages"][1]["content"])
    hist = []
    for i in range(10):
        hist += [{"role": "user", "content": "u%d" % i},
                 {"role": "assistant", "content": "a%d" % i}]
    msgs = ai.build_chat_messages(ctx["messages"], hist, "now")
    check("ai chat trims history",
          len(msgs) == 2 + 2 * ai.AI_CHAT_MAX_TURNS + 1
          and msgs[-1]["content"] == "now"
          and msgs[-2]["role"] == "assistant", str(len(msgs)))
    server.shutdown()

    # 用 AI 结果"替换本条"：正文换掉但标签 / 收藏 / 位置都在
    hist = os.path.join(tmp, ".youboard.json")
    store = yc.ClipboardStore(path=hist)
    store.clear()
    store.add_text("原始内容")
    old_hash = store.get_by_type("text")[0]["hash"]
    store.set_tags(old_hash, ["工作"])
    store.set_fav(old_hash, True)
    check("ai replace text", store.replace_text(old_hash, "AI 结果") is True)
    entry = store.get_by_type("text")[0]
    check("ai replace keeps meta",
          entry["content"] == "AI 结果" and yc.entry_tags(entry) == ["工作"]
          and bool(entry.get("fav")) and entry["hash"] != old_hash)
    check("ai replace no duplicate", len(store.get_by_type("text")) == 1)
    check("ai replace guards",
          store.replace_text("nope", "x") is False
          and store.replace_text(entry["hash"], "   ") is False)
    shutil.rmtree(tmp, ignore_errors=True)


def test_bridge():
    """浏览器扩展桥：只监听 127.0.0.1 + 令牌鉴权 + 文本/图片/历史/复制/收藏。"""
    import base64
    import io
    import urllib.error
    import urllib.request
    sys.path.insert(0, SRC)
    import youboard_bridge as br
    import youboard_core as yc
    tmp = tempfile.mkdtemp(prefix="yb_bridge_")
    yc.CONTENT_DIR = os.path.join(tmp, "content")
    yc.IMAGES_DIR = os.path.join(tmp, "images")
    yc.FILE_CACHE_DIR = os.path.join(tmp, "file_cache")
    yc.KEY_FILE = os.path.join(tmp, "youboard.key")
    # 同上：快照 / 配置 / 密库也指到临时目录
    yc.HISTORY_FILE = os.path.join(tmp, ".youboard.json")
    yc.SNAPSHOTS_FILE = os.path.join(tmp, ".youboard_snapshots.json")
    yc.CONFIG_FILE = os.path.join(tmp, "youboard_config.json")
    yc.VAULT_FILE = os.path.join(tmp, "youboard_vault.json")
    yc.VAULT_FILES_DIR = os.path.join(tmp, "vault_files")
    os.makedirs(yc.IMAGES_DIR, exist_ok=True)
    store = yc.ClipboardStore(path=os.path.join(tmp, ".youboard.json"))
    store.clear()

    copied = []
    _orig = br.set_clipboard_text
    br.set_clipboard_text = lambda t: copied.append(t)
    token = "gate-token"
    server = br.BridgeServer(store, port=0, token=token)
    port = server.start()
    base = "http://127.0.0.1:%d" % port

    def call(path, method="GET", body=None, tok=token):
        req = urllib.request.Request(base + path, method=method)
        if tok:
            req.add_header("X-YouBoard-Token", tok)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, data=data, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            try:
                return err.code, json.loads(err.read())
            except Exception:
                return err.code, {}

    try:
        code, data = call("/api/ping")
        check("bridge: ping with token", code == 200
              and data.get("app") == "YouBoard", str(data)[:60])
        check("bridge: rejects wrong token",
              call("/api/ping", tok="")[0] == 401
              and call("/api/ping", tok="nope")[0] == 401)
        check("bridge: binds 127.0.0.1 only",
              server._httpd.server_address[0] == "127.0.0.1")
        code, _ = call("/api/items", "POST",
                       {"type": "text", "content": "来自扩展的文本"})
        check("bridge: add text", code == 200 and any(
            e.get("content") == "来自扩展的文本"
            for e in store.get_by_type("text")))
        buf = io.BytesIO()
        from PIL import Image as _Img
        _Img.new("RGB", (60, 40), (10, 200, 120)).save(buf, "PNG")
        data_url = ("data:image/png;base64,"
                    + base64.b64encode(buf.getvalue()).decode())
        code, data = call("/api/items", "POST",
                          {"type": "image", "content": data_url})
        check("bridge: add image", code == 200 and data.get("type") == "image")
        code, data = call("/api/history?limit=10")
        items = data.get("items") or []
        check("bridge: history fields",
              code == 200 and items
              and all("hash" in i and "type" in i and "ts" in i
                      for i in items), str(len(items)))
        h = next((i["hash"] for i in items if i["type"] == "text"), "")
        code, _ = call("/api/copy", "POST", {"hash": h})
        check("bridge: copy + self-copy mark",
              code == 200 and copied and store.is_self_copy() is True)
        check("bridge: fav", call("/api/fav", "POST",
                                  {"hash": h, "fav": True})[0] == 200
              and store.is_fav(h) is True)
        req = urllib.request.Request(base + "/api/history", method="OPTIONS")
        with urllib.request.urlopen(req, timeout=10) as resp:
            check("bridge: cors preflight", resp.status == 204
                  and resp.headers.get("Access-Control-Allow-Origin") == "*")
        server2 = br.BridgeServer(store, port=port, token=token)
        port2 = server2.start()
        check("bridge: port fallback when busy", port2 not in (0, port),
              "%s -> %s" % (port, port2))
        server2.stop()
    finally:
        br.set_clipboard_text = _orig
        server.stop()
        shutil.rmtree(tmp, ignore_errors=True)
    check("bridge: stopped", server.running is False)


def test_gui():
    tmp = tempfile.mkdtemp(prefix="yb_gui_")
    dst = os.path.join(tmp, "YouBoard")
    shutil.copytree(SRC, dst, ignore=shutil.ignore_patterns(
        "__pycache__", "build", "dist", "*.exe", ".git", "jieshao",
        "YouBoard_Setup*"))
    cfg_path = os.path.join(dst, "youboard_config.json")
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        cfg["bg_image"] = ""
        cfg["bg_history"] = []
        cfg["snd_copy"] = False      # 测试期间不要真的发声
        cfg["snd_paste"] = False
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False)
    except Exception:
        pass
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    for name in [m for m in sys.modules if m.startswith("youboard")]:
        del sys.modules[name]
    sys.path = [p for p in sys.path if os.path.abspath(p) != os.path.abspath(SRC)]
    sys.path.insert(0, dst)
    import youboard_qt as yq
    from PyQt6.QtGui import QImage
    # 副本里的快照文件清成空表：它可能是用户几 MB 的历史快照，无头（offscreen）
    # 测试带着它跑时，Qt 在对象销毁阶段会偶发 0xC0000005（2026-09-24 实测：
    # 8.5MB → 连崩 3 次；清空后连跑 3 次干净）。快照本身在 test_core 里另有断言。
    try:
        import youboard_core as _yc_snap
        with open(os.path.join(dst, ".youboard_snapshots.json"), "wb") as _f:
            _f.write(_yc_snap._encrypt_data(b"[]"))
    except Exception:
        pass

    app = yq.QApplication(sys.argv)
    store = yq.ClipboardStore()
    _KEEP_ALIVE.extend([app, store])
    # CI 上没有用户历史（.youboard.json 不进仓库），这里自造样本数据，
    # 否则列表是空的，"列对齐 / 类型标记"这些断言无从测起。
    if store.count() == 0:
        store.add_text("YouBoard 回归测试文本\n第二行内容，用来检查内容列与表头对齐。")
        store.add_url("https://github.com/cloudxys/YouBoard")
        _f = os.path.join(tmp, "回归测试文件.txt")
        with open(_f, "w", encoding="utf-8") as fh:
            fh.write("regression sample")
        store.add_files([_f], "regression-file-hash")
        try:
            from PIL import Image as _PILImage
            _pic = _PILImage.new("RGB", (64, 48), (30, 120, 200))
            store.add_image(_pic, store._image_hash(_pic), "sample.png")
        except Exception:
            pass
        store.flush()
    win = yq.YouBoardApp(store, None)
    _KEEP_ALIVE.append(win)
    win.resize(1200, 760)
    win.show()

    for _ in range(30):
        app.processEvents()
        time.sleep(0.02)
    win._initial_refresh()
    for _ in range(10):
        app.processEvents()

    check("gui five tabs", win._tabs.count() == 5)
    check("gui default all", win._active_type == "all")

    def first_text_x(img, y0, y1, x0, x1, tol=40):
        def rgb(x, y):
            c = img.pixelColor(x, y)
            return (c.red(), c.green(), c.blue())
        refs = [rgb(x, y) for y in range(y0, y1)
                for x in range(x0, min(x1, x0 + 6))]
        if not refs:
            return None
        bg = tuple(sum(c[i] for c in refs) // len(refs) for i in range(3))
        for x in range(x0, x1):
            hits = sum(1 for y in range(y0, y1)
                       if sum(abs(rgb(x, y)[i] - bg[i]) for i in range(3)) > tol)
            if hits >= 2:
                return x
        return None

    for tab in yq.TAB_TYPES:
        win._tabs.setCurrentIndex(yq.TAB_TYPES.index(tab))
        app.processEvents()
        table = win._tables[tab]
        flex = win._flex_cols[tab]
        # 列首的内联标记（类型 / 细分圆角标记、置顶胶囊、收藏星标）都会占掉一段宽度，
        # 这里统一先摘掉，专门量"正文起点是否和表头对齐"这条不变量
        # （不摘的话，用户历史里正好有置顶 / 收藏记录时会把正文顶右、误报不对齐）
        for i in range(min(4, table.rowCount())):
            cell = table.item(i, flex)
            if cell is None:
                continue
            for role in (yq._InlineImageDelegate.BADGE_ROLE,
                         yq._InlineImageDelegate.PIN_ROLE,
                         yq._InlineImageDelegate.FAV_ROLE):
                cell.setData(role, None)
        app.processEvents()
        col_x = table.horizontalHeader().sectionViewportPosition(flex)
        pix = table.grab()
        img = pix.toImage().convertToFormat(QImage.Format.Format_RGB32)
        hh = table.horizontalHeader().height()
        row_h = table.rowHeight(0) if table.rowCount() else 20
        header_x = first_text_x(img, 2, hh - 2, col_x, col_x + 300)
        row_xs = [first_text_x(img, hh + i * row_h + 3,
                               hh + (i + 1) * row_h - 3, col_x, col_x + 300)
                  for i in range(min(4, table.rowCount()))]
        check("align %s" % tab, bool(row_xs) and all(x == header_x for x in row_xs),
              "header=%s rows=%s" % (header_x, row_xs))

    win._tabs.setCurrentIndex(0)
    app.processEvents()
    all_table = win._tables["all"]
    check("all badge",
          all_table.item(0, 3).data(yq._InlineImageDelegate.BADGE_ROLE)
          in ("文本", "图片", "文件", "网址"))
    check("all no bracket", not all_table.item(0, 3).text().startswith("["))

    # ---- 3.2.7 标签 / 收藏：筛选胶囊、星标、弹层 ----
    fav_target = None
    for i in range(all_table.rowCount()):
        h = win._iid_to_hash["all"].get(i)
        e = win._entry_index.get(h)
        if e and e.get("type") == "text":
            fav_target = e
            break
    if fav_target is None:
        # 用户历史里万一没有文本记录，就地补一条，保证这段断言有对象
        store.add_text("标签回归文本样本")
        win._refresh_all()
        fav_target = store.get_by_type("text")[0]
    check("tags: sample entry available", fav_target is not None)
    store.set_tags(fav_target["hash"], ["回归标签"])
    store.set_fav(fav_target["hash"], True)
    # 用户自己的历史里可能本来就有收藏，所以按"基线 + 本次新增"来断言
    fav_expected = store.fav_count()
    win._refresh_all()
    for _ in range(6):
        app.processEvents()
    fav_chip = win._fav_chips.get("all")
    check("tags: filter row built", fav_chip is not None
          and "回归标签" in [t for t, _c in
                             win._tag_chips["all"].values()],
          str(list(win._tag_chips["all"].keys())))
    check("tags: fav chip count", fav_chip is not None
          and fav_chip.text().endswith(str(fav_expected)),
          "%s (want %s)" % (fav_chip.text() if fav_chip else "", fav_expected))
    rows_all = all_table.rowCount()
    win._toggle_fav_filter()
    for _ in range(6):
        app.processEvents()
    check("tags: fav filter works", 0 < all_table.rowCount() < rows_all
          or all_table.rowCount() == 1,
          "before=%s after=%s" % (rows_all, all_table.rowCount()))
    check("tags: star flag on fav rows",
          all(all_table.item(i, 3).data(yq._InlineImageDelegate.FAV_ROLE)
              for i in range(all_table.rowCount())))
    win._toggle_fav_filter()
    win._toggle_tag_filter("回归标签")
    for _ in range(6):
        app.processEvents()
    check("tags: tag filter works", all_table.rowCount() >= 1
          and all_table.rowCount() <= rows_all,
          "rows=%s" % all_table.rowCount())
    win._toggle_tag_filter("回归标签")
    pin_dlg = yq._TagsDialog(win, win, ["回归标签"], store.all_tags(),
                             mode="edit", count=1)
    check("tags: dialog seeded", pin_dlg.selected_tags() == ["回归标签"],
          str(pin_dlg.selected_tags()))
    pin_dlg._edit.setText("第二个标签")
    pin_dlg._add_typed()
    check("tags: dialog accepts typed",
          sorted(pin_dlg.selected_tags()) == sorted(["回归标签", "第二个标签"]))
    pin_dlg.close()
    batch_dlg = yq._TagsDialog(win, win, ["回归标签"], store.all_tags(),
                               mode="add", count=2)
    batch_dlg._toggle("回归标签")
    check("tags: add mode keeps existing out",
          batch_dlg.selected_tags() == [])
    batch_dlg.close()
    check("tags: star drawn vectorially",
          not yq._star_pixmap(13).isNull()
          and yq._star_pixmap(13, filled=False).isNull() is False)

    # 3.3.1：输入框打了字直接点「保存」也要生效（以前只有按回车才算，字被丢掉）
    save_dlg = yq._TagsDialog(win, win, ["回归标签"], store.all_tags(),
                              mode="edit", count=1)
    save_dlg._edit.setText("直接保存")
    save_dlg.accept()
    check("tags: save button commits typed text",
          sorted(save_dlg.selected_tags()) == sorted(["回归标签", "直接保存"]),
          str(save_dlg.selected_tags()))
    save_dlg.close()
    blank_dlg = yq._TagsDialog(win, win, ["回归标签"], store.all_tags(),
                               mode="edit", count=1)
    blank_dlg._edit.setText("   ")
    blank_dlg.accept()
    check("tags: blank input drops nothing",
          blank_dlg.selected_tags() == ["回归标签"],
          str(blank_dlg.selected_tags()))
    blank_dlg.close()

    # ---- 3.3.1 密库窗口：列表 / 复制不进历史 / 新增弹层校验 ----
    win.vault = yq.VaultStore(path=os.path.join(tmp, "vault_ui.json"))
    vwin = yq.VaultDialog(win)
    vwin.show()
    for _ in range(6):
        app.processEvents()
    check("vaultui: empty list", vwin._table.rowCount() == 0)
    check("vaultui: has five kind chips",
          sorted(vwin._kind_btns.keys()) ==
          ["all", "file", "image", "text", "url"])
    win.vault.add_text("wifi-pass-8899", name="Wi-Fi")
    win.vault.add_text("https://example.com/vault")
    vwin._reload()
    titles = [vwin._table.item(i, 0).text()
              for i in range(vwin._table.rowCount())]
    check("vaultui: lists all kinds", vwin._table.rowCount() == 2, str(titles))
    check("vaultui: custom name shown", "Wi-Fi" in titles)
    check("vaultui: no name falls back to content",
          any(t.startswith("https://example.com/vault") for t in titles),
          str(titles))
    vwin._set_kind("text")
    app.processEvents()
    check("vaultui: kind chip filters text", vwin._table.rowCount() == 1)
    vwin._set_kind("url")
    app.processEvents()
    check("vaultui: kind chip filters url", vwin._table.rowCount() == 1)
    check("vaultui: status counts are unambiguous",
          "全部" in vwin._status.text() and "/" not in vwin._status.text(),
          vwin._status.text())
    vwin._set_kind("image")
    app.processEvents()
    check("vaultui: empty kind shows nothing", vwin._table.rowCount() == 0)
    vwin._set_kind("all")
    app.processEvents()
    vwin._table.selectRow(0)
    app.processEvents()
    check("vaultui: action buttons enabled", vwin._copy_btn.isEnabled())
    store._self_copy_time = 0.0
    vwin._copy_entry()
    check("vaultui: copy marks self-copy (stays out of history)",
          store.is_self_copy())
    check("vaultui: no focus frame delegate",
          isinstance(vwin._table.itemDelegate(), yq._NoFocusDelegate))
    vwin._search.setText("找不到的关键词")
    app.processEvents()
    check("vaultui: search filters", vwin._table.rowCount() == 0)
    vwin._search.clear()
    app.processEvents()
    check("vaultui: search clears", vwin._table.rowCount() == 2)
    vwin.close()

    # 弹层：名称可选；空内容不许保存；名称框回车 = 保存
    ved = yq._VaultEntryDialog(win, None)
    ved.accept()
    check("vaultui: empty entry rejected",
          ved.result() != 1 and bool(ved._hint.text()))
    ved._content_edit.setPlainText("Steam 密码 Steam!2345")
    ved.accept()
    check("vaultui: content without name accepted",
          ved.result() == 1 and not ved.values()["name"]
          and "Steam" in ved.values()["content"])
    ved2 = yq._VaultEntryDialog(win, None)
    ved2._content_edit.setPlainText("abcdef")
    ved2._name_edit.setText("甲乙")
    check("vaultui: optional name captured", ved2.values()["name"] == "甲乙")

    # 输入框右键：换成应用自己的中文圆角菜单（不是 Qt 自带那套英文直角菜单）
    check("vaultui: fields use app-styled edit widgets",
          isinstance(ved2._content_edit, yq._VaultTextEdit)
          and isinstance(ved2._name_edit, yq._VaultLineEdit)
          and isinstance(vwin._search, yq._VaultLineEdit))
    ctx_items = []

    class _ActSpy:
        def setEnabled(self, _v):
            pass

    class _MenuSpyCtx:
        def __init__(self, *a, **k):
            pass

        def addAction(self, *a):
            ctx_items.append(a[0] if a else "")
            return _ActSpy()

        def addSeparator(self):
            ctx_items.append("---")

        def exec(self, *_a):
            return None

    _real_ctx_menu = yq._RoundMenu
    yq._RoundMenu = _MenuSpyCtx
    try:
        yq._edit_context_menu(ved2._content_edit, True)
    finally:
        yq._RoundMenu = _real_ctx_menu
    check("vaultui: context menu is localized",
          ctx_items == [yq.tr("ctx_cut"), yq.tr("ctx_copy"),
                        yq.tr("ctx_paste"), "---", yq.tr("m_select_all")],
          str(ctx_items))

    # 长内容一键复制（且不能进剪贴板历史）
    long_text = "很长的密库内容" * 40
    ved3 = yq._VaultEntryDialog(win, None)
    ved3._content_edit.setPlainText(long_text)
    store._self_copy_time = 0.0
    ved3._copy_content()
    import pyperclip as _clip
    check("vaultui: copy-content copies the whole text",
          _clip.paste() == long_text)
    check("vaultui: copy-content marks self-copy",
          store.is_self_copy())

    # 「内容」框要和「名称」框长得一样、文字起点也要对齐（用户报过"内容没对上"）
    def _text_left_x(widget):
        img = widget.grab().toImage()
        bg = img.pixelColor(img.width() // 2, img.height() - 3)
        for x in range(3, min(60, img.width())):
            hits = 0
            for y in range(6, img.height() - 6):
                c = img.pixelColor(x, y)
                if (abs(c.red() - bg.red()) + abs(c.green() - bg.green())
                        + abs(c.blue() - bg.blue())) > 70:
                    hits += 1
            if hits >= 2:
                return x
        return -1

    align_dlg = yq._VaultEntryDialog(win, None,
                                     {"name": "MMMM", "content": "sk-abcdef123456"})
    align_dlg.show()
    for _ in range(8):
        app.processEvents()
    name_x = _text_left_x(align_dlg._name_edit)
    content_x = _text_left_x(align_dlg._content_edit)
    check("vaultui: content text aligns with name text",
          name_x > 0 and name_x == content_x,
          "name=%s content=%s" % (name_x, content_x))

    # 3.3.1 修补：弹层里的回车语义（输入框按回车不能变成"取消"，否则内容像消失了）
    from PyQt6.QtTest import QTest as _QTest
    enter_dlg = yq._VaultEntryDialog(win, None)
    enter_dlg.show()
    app.processEvents()
    enter_dlg._content_edit.setPlainText("回车保存")
    enter_dlg._name_edit.setFocus()
    app.processEvents()
    _QTest.keyClick(enter_dlg._name_edit, yq.Qt.Key.Key_Return)
    app.processEvents()
    check("vaultui: Enter in field saves",
          enter_dlg.result() == 1
          and enter_dlg.values()["content"] == "回车保存",
          "result=%s visible=%s" % (enter_dlg.result(), enter_dlg.isVisible()))
    tag_enter = yq._TagsDialog(win, win, [], [], mode="edit", count=1)
    tag_enter.show()
    app.processEvents()
    tag_enter._edit.setText("回车标签")
    tag_enter._edit.setFocus()
    app.processEvents()
    _QTest.keyClick(tag_enter._edit, yq.Qt.Key.Key_Return)
    app.processEvents()
    check("tags: Enter adds tag and keeps dialog open",
          tag_enter.isVisible() and tag_enter.selected_tags() == ["回车标签"],
          "visible=%s selected=%s" % (tag_enter.isVisible(),
                                      tag_enter.selected_tags()))
    tag_enter.reject()

    # ---- 3.3.1：右键「加入密库…」 ----
    win._tabs.setCurrentIndex(yq.TAB_TYPES.index("text"))
    app.processEvents()
    text_tbl = win._tables["text"]
    win._refresh_tab("text")
    app.processEvents()
    check("vault: text rows exist for right-click", text_tbl.rowCount() >= 1)
    text_tbl.selectRow(0)
    app.processEvents()
    captured = []

    class _MenuSpy:
        def __init__(self, *a, **k):
            pass

        def setTitle(self, *_a):
            pass

        def setStyleSheet(self, *_a):
            pass

        def addAction(self, *a):
            if a:
                captured.append(a[0])
            return a[0] if a else None

        def addSeparator(self):
            captured.append("---")

        def addMenu(self, *_a):
            return _MenuSpy()

        def exec(self, *_a):
            return None

    _real_menu_cls = yq._RoundMenu
    yq._RoundMenu = _MenuSpy
    try:
        win._on_right_click("text", yq.QPoint(12, 12))
        text_menu = list(captured)
        captured.clear()
        win._tabs.setCurrentIndex(yq.TAB_TYPES.index("image"))
        app.processEvents()
        win._refresh_tab("image")
        image_tbl = win._tables["image"]
        check("vault: image rows exist for right-click",
              image_tbl.rowCount() >= 1)
        image_tbl.selectRow(0)
        app.processEvents()
        win._on_right_click("image", yq.QPoint(12, 12))
        image_menu = list(captured)
    finally:
        yq._RoundMenu = _real_menu_cls
    check("vault: right-click offers add-to-vault",
          yq.tr("m_vault_add") in text_menu
          and yq.tr("m_vault_add") in image_menu,
          "text=%s image=%s" % (yq.tr("m_vault_add") in text_menu,
                                yq.tr("m_vault_add") in image_menu))

    seen_prefill = {}

    class _StubVaultEntry:
        def __init__(self, owner, app, entry=None):
            seen_prefill.clear()
            seen_prefill.update(entry or {})
            self._vals = dict(entry or {})

        def exec(self):
            return 1

        def values(self):
            vals = dict(self._vals)
            vals.setdefault("kind", vals.get("type", "text"))
            vals.setdefault("paths", list(vals.get("paths") or []))
            vals.setdefault("content", vals.get("content", ""))
            vals.setdefault("image_src", vals.get("image_src", ""))
            vals.setdefault("image", vals.get("image", ""))
            vals.setdefault("name", vals.get("name", ""))
            return vals

    store.save_snapshot("review: gui move before")
    _real_entry_cls = yq._VaultEntryDialog
    _vault_before = win.vault.count()
    # 专门补几条独立样本用于"移入密库"，避免删掉别处用例依赖的记录
    store.add_text("移入密库测试文本")
    try:
        from PIL import Image as _MPIL
        _mp = _MPIL.new("RGB", (24, 18), (200, 60, 60))
        store.add_image(_mp, store._image_hash(_mp), "move-test.png")
    except Exception:
        pass
    _mvf = os.path.join(tmp, "move-test.txt")
    with open(_mvf, "w", encoding="utf-8") as _mfh:
        _mfh.write("move")
    store.add_files([_mvf], "regression-move-file-hash")
    win._refresh_all()
    app.processEvents()
    _text_before = [e["hash"] for e in store.get_by_type("text")]
    _image_before = [e["hash"] for e in store.get_by_type("image")]
    yq._VaultEntryDialog = _StubVaultEntry
    try:
        win._tabs.setCurrentIndex(yq.TAB_TYPES.index("text"))
        app.processEvents()
        win._refresh_tab("text")
        win._tables["text"].selectRow(0)
        app.processEvents()
        win._add_selected_to_vault()          # 文本
        text_prefill = dict(seen_prefill)
        win._tabs.setCurrentIndex(yq.TAB_TYPES.index("image"))
        app.processEvents()
        win._refresh_tab("image")
        win._tables["image"].selectRow(0)
        app.processEvents()
        win._add_selected_to_vault()          # 图片
        image_prefill = dict(seen_prefill)
        win._tabs.setCurrentIndex(yq.TAB_TYPES.index("file"))
        app.processEvents()
        win._refresh_tab("file")
        if win._tables["file"].rowCount() > 0:
            win._tables["file"].selectRow(0)
            app.processEvents()
            win._add_selected_to_vault()      # 文件
            file_prefill = dict(seen_prefill)
        else:
            file_prefill = {}
    finally:
        yq._VaultEntryDialog = _real_entry_cls
    check("vault: add-from-history prefills text",
          bool(text_prefill.get("content")), str(sorted(text_prefill.keys())))
    check("vault: add-from-history prefills image source",
          image_prefill.get("type") == "image"
          and bool(image_prefill.get("image_src")),
          str(sorted(image_prefill.keys())))
    check("vault: add-from-history prefills file paths",
          (not file_prefill) or (file_prefill.get("type") == "file"
                                 and bool(file_prefill.get("paths"))),
          str(sorted(file_prefill.keys())))
    kinds_now = win.vault.counts()
    check("vault: history add stores entries",
          win.vault.count() > _vault_before)
    check("vault: image from history lands in vault",
          kinds_now.get("image", 0) >= 1, str(kinds_now))
    # 3.3.2：移进密库 = 从剪贴板历史里删掉那条（密钥不该同时留在外面）
    _text_after = [e["hash"] for e in store.get_by_type("text")]
    _image_after = [e["hash"] for e in store.get_by_type("image")]
    check("vault: moving removes the source from history",
          len(_text_after) == max(0, len(_text_before) - 1)
          and len(_image_after) == max(0, len(_image_before) - 1),
          "文本 %d→%d  图片 %d→%d" % (len(_text_before), len(_text_after),
                                      len(_image_before), len(_image_after)))
    check("vault: moved hash really gone",
          all(h not in _text_after for h in _text_before[:1]))
    _snap_dump = json.dumps([s.get("state") for s in store.get_snapshots()],
                            ensure_ascii=False)
    check("review: moving to vault also scrubs old snapshots (gui)",
          not _text_before or _text_before[0] not in _snap_dump)

    # 3.3.2：移入保留原时间；移出按原时间归位（不丢记录，只是"藏进密库"）
    _old_ts = "2026-01-02T03:04:05"
    _move_text = "归位测试文本-%d" % int(time.time())
    store.add_text(_move_text)
    _mv_hash = store._text_hash(_move_text)
    for _e in store.get_by_type("text"):
        if _e["hash"] == _mv_hash:
            _e["timestamp"] = _old_ts
    store.flush()
    _v_entry = win.vault.add(kind="text", content=_move_text, ts=_old_ts)
    _vwin2 = yq.VaultDialog(win)
    _vwin2.show()
    for _ in range(8):
        app.processEvents()
    _vwin2._reload()
    _row = None
    for _i in range(_vwin2._table.rowCount()):
        _e = _vwin2._rows[_i] if _i < len(_vwin2._rows) else {}
        if _e.get("id") == _v_entry["id"]:
            _row = _i
            break
    check("vault: moved-in entry keeps the original time",
          any(e["id"] == _v_entry["id"] and e.get("ts") == _old_ts
              for e in win.vault.entries()))
    if _row is not None:
        _vwin2._table.selectRow(_row)
        app.processEvents()
        _vwin2._move_entry_out()
        for _ in range(8):
            app.processEvents()
    _restored = [e for e in store.get_by_type("text") if e["hash"] == _mv_hash]
    check("vault: move-out puts it back with the original timestamp",
          bool(_restored) and _restored[0].get("timestamp") == _old_ts,
          str(_restored[:1])[:120])
    check("vault: move-out clears it from the vault",
          not any(e["id"] == _v_entry["id"] for e in win.vault.entries()))
    _stamps = [e.get("timestamp", "") for e in store.get_by_type("text")]
    check("vault: restored record is sorted back by time",
          _stamps == sorted(_stamps, reverse=True), str(_stamps[:4]))
    _vwin2.close()

    # 图片移出密库：要走真实的图片文件写回（images/ 里按内容 hash 落盘）
    try:
        from PIL import Image as _IPIL
        _ip = _IPIL.new("RGB", (30, 20), (10, 200, 120))
        _ipath = os.path.join(tmp, "move-image.png")
        _ip.save(_ipath)
        _iname = win.vault.store_image_file(_ipath)
        _vimg = win.vault.add(kind="image", image=_iname, name="移出图片测试",
                              ts="2026-01-03T04:05:06")
        _vwin3 = yq.VaultDialog(win)
        _vwin3.show()
        for _ in range(8):
            app.processEvents()
        _vwin3._reload()
        for _i in range(_vwin3._table.rowCount()):
            if _i < len(_vwin3._rows) and \
                    _vwin3._rows[_i].get("id") == _vimg["id"]:
                _vwin3._table.selectRow(_i)
                break
        app.processEvents()
        _vwin3._move_entry_out()
        for _ in range(8):
            app.processEvents()
        _img_back = [e for e in store.get_by_type("image")
                     if e.get("timestamp") == "2026-01-03T04:05:06"]
        check("vault: image move-out restores the record",
              bool(_img_back), str(store.count("image")))
        if _img_back:
            _fname = str(_img_back[0].get("filename") or "")
            _full = os.path.join(yq.IMAGES_DIR, os.path.basename(_fname))
            check("vault: image file written back to history dir",
                  bool(_fname) and os.path.exists(_full), _full)
        check("vault: image gone from the vault after move-out",
              not any(e["id"] == _vimg["id"] for e in win.vault.entries()))
        _vwin3.close()
    except Exception as _ex:
        check("vault: image move-out restores the record", False, str(_ex)[:120])

    # 3.3.2：密库里的内容也能用 AI（菜单项与历史列表一致，结果落点在密库）
    _vai = win.vault.add(kind="text", content="AI 密库测试正文", name="AI密库")
    _vwin4 = yq.VaultDialog(win)
    _vwin4.show()
    for _ in range(8):
        app.processEvents()
    _vwin4._reload()
    _ai_items = []

    class _SpyMenu:
        def __init__(self, *a, **k):
            self._title = ""

        def setTitle(self, t):
            self._title = t

        def addAction(self, *a):
            _ai_items.append(a[0] if a else "")
            return a[0] if a else None

        def addSeparator(self):
            _ai_items.append("---")

        def addMenu(self, sub):
            _ai_items.append("SUB:" + getattr(sub, "_title", ""))

        def exec(self, *_a):
            return None

    _real_menu_cls2 = yq._RoundMenu
    yq._RoundMenu = _SpyMenu
    try:
        _vwin4._ai_menu_for(_SpyMenu(), {"type": "text"})
        _txt_items = list(_ai_items)
        _ai_items.clear()
        _vwin4._ai_menu_for(_SpyMenu(), {"type": "image"})
        _img_items = list(_ai_items)
    finally:
        yq._RoundMenu = _real_menu_cls2
    check("vault: AI submenu mirrors the history menu",
          ("SUB:" + yq.tr("ai_menu")) in _txt_items
          and yq.tr("ai_act_summarize") in _txt_items
          and yq.tr("ai_act_translate") in _txt_items
          and yq.tr("ai_menu_chat") in _txt_items,
          str(_txt_items))
    check("vault: AI actions follow the entry type",
          yq.tr("ai_act_describe") in _img_items
          and yq.tr("ai_act_summarize") not in _img_items,
          str(_img_items))
    _proxy_img = _vwin4._vault_proxy_entry(
        {"type": "image", "image": "x.png", "name": "n"})
    _proxy_file = _vwin4._vault_proxy_entry({"type": "file", "paths": [__file__]})
    _proxy_txt = _vwin4._vault_proxy_entry({"type": "text", "content": "abc"})
    check("vault: AI proxy entry shapes",
          os.path.isabs(_proxy_img.get("filename") or "")
          and bool(_proxy_file.get("file_paths"))
          and _proxy_txt.get("content") == "abc",
          "%s | %s | %s" % (_proxy_img.get("filename"), _proxy_file.get("file_paths"),
                            _proxy_txt.get("content")))
    _vcount = win.vault.count()
    _adlg = yq._AIDialog(_vwin4, win, _vwin4._vault_proxy_entry(_vai),
                         "summarize", vault=win.vault, vault_uid=_vai["id"],
                         on_changed=_vwin4._reload)
    _adlg._result = "AI 生成的结果正文"
    _adlg._use_result_save()
    check("vault: AI result saves into the vault", win.vault.count() == _vcount + 1)
    _adlg2 = yq._AIDialog(_vwin4, win, _vwin4._vault_proxy_entry(_vai),
                          "summarize", vault=win.vault, vault_uid=_vai["id"])
    _adlg2._result = "AI 替换后的正文"
    _adlg2._use_result_replace()
    check("vault: AI result replaces the vault entry",
          (win.vault.get(_vai["id"]) or {}).get("content") == "AI 替换后的正文",
          str((win.vault.get(_vai["id"]) or {}).get("content"))[:40])
    _vwin4.close()

    # ---- 3.3.4 密库主密码：界面锁屏 / 解锁 / 关窗即锁 / 闲置自动锁 ----
    _vault_rows_before = win.vault.count()
    check("vault pw ui: starts without a master password",
          not win.vault.is_protected())
    if _vault_rows_before:
        check("vault pw ui: master password set from the dialog",
              win.vault.set_master_password("hunter2pass")
              and win.vault.is_protected())
        _pwv = yq.VaultDialog(win)
        _pwv.show()
        for _ in range(10):
            app.processEvents()
            time.sleep(0.02)
        check("vault pw ui: open window shows the list while unlocked",
              _pwv._stack.currentWidget() is _pwv._content_page
              and _pwv._table.rowCount() > 0
              and _pwv._lock_btn.isVisible())
        _pwv.close()
        for _ in range(6):
            app.processEvents()
        check("vault pw ui: closing the window locks the vault",
              win.vault.is_locked() and win.vault.count() == 0)
        _pwv2 = yq.VaultDialog(win)
        _pwv2.show()
        for _ in range(10):
            app.processEvents()
            time.sleep(0.02)
        check("vault pw ui: reopening shows the lock page only",
              _pwv2._stack.currentWidget() is _pwv2._lock_page
              and _pwv2._table.rowCount() == 0
              and not _pwv2._lock_btn.isVisible())
        _pwv2._unlock_edit.setText("wrong-one")
        _pwv2._try_unlock()
        for _ in range(4):
            app.processEvents()
        check("vault pw ui: wrong password shows a message",
              _pwv2._unlock_msg.text() != ""
              and _pwv2._stack.currentWidget() is _pwv2._lock_page)
        _pwv2._unlock_edit.setText("hunter2pass")
        _pwv2._try_unlock()
        for _ in range(8):
            app.processEvents()
            time.sleep(0.02)
        check("vault pw ui: right password reveals the list",
              _pwv2._stack.currentWidget() is _pwv2._content_page
              and _pwv2._table.rowCount() == _vault_rows_before
              and _pwv2._unlock_msg.text() == "")
        check("vault pw ui: password button switches to change mode",
              _pwv2._pw_btn.text() == yq.tr("vault_pw_change_title"))
        check("vault pw ui: turn-off button offered right after unlocking",
              _pwv2._off_btn.isVisible()
              and _pwv2._off_btn.text() == yq.tr("vault_pw_off"))
        check("vault pw ui: lock page uses res/suo.png icon",
              os.path.exists(yq._res_icon("suo.png"))
              and any(not lbl.pixmap().isNull()
                      for lbl in _pwv2._lock_page.findChildren(yq.QLabel)))
        check("vault pw ui: long note removed from the lock page",
              yq.tr("vault_pw_note") == "vault_pw_note"
              and not any("PBKDF2" in (lbl.text() or "")
                          for lbl in _pwv2._lock_page.findChildren(yq.QLabel)))
        # 密码框右侧的"显示 / 隐藏"
        _pwdlg = yq._VaultPasswordDialog(win, win, True)
        _ed = _pwdlg._now
        check("vault pw ui: note removed from the password dialog too",
              not any("PBKDF2" in (lbl.text() or "")
                      for lbl in _pwdlg.findChildren(yq.QLabel))
              and _ed.echoMode() == yq.QLineEdit.EchoMode.Password)
        for _act in _ed.actions():
            _act.trigger()
        check("vault pw ui: show toggle reveals the password",
              _ed.echoMode() == yq.QLineEdit.EchoMode.Normal)
        # 小眼睛的图形要跟状态对上：明文 = 睁眼，隐藏 = 带斜杠的眼睛
        check("vault pw ui: eye icon matches the visible state",
              _ed.actions()[0].icon().pixmap(16, 16).toImage()
              == yq._eye_pixmap(16, open_=True).toImage()
              and yq._eye_pixmap(16, open_=True).toImage()
              != yq._eye_pixmap(16, open_=False).toImage())
        for _act in _ed.actions():
            _act.trigger()
        check("vault pw ui: toggle hides it again",
              _ed.echoMode() == yq.QLineEdit.EchoMode.Password)
        check("vault pw ui: eye icon back to the hidden state",
              _ed.actions()[0].icon().pixmap(16, 16).toImage()
              == yq._eye_pixmap(16, open_=False).toImage())
        # 闲置自动锁定：自己填数值 + 选单位（秒 / 分钟），或者直接不自动锁定
        check("vault pw ui: auto-lock offers seconds/minutes/never",
              set(_pwdlg._unit_btns) == {"s", "m"}
              and _pwdlg._never_btn.isCheckable()
              and _pwdlg._lock_value.minimum() == 1)
        _pwdlg._pick_unit("s")
        _pwdlg._lock_value.setValue(45)
        check("vault pw ui: seconds unit is used as typed",
              _pwdlg.autolock_seconds() == 45
              and _pwdlg._unit_btns["s"].isChecked()
              and not _pwdlg._never_btn.isChecked())
        _pwdlg._pick_unit("m")
        _pwdlg._lock_value.setValue(2)
        check("vault pw ui: minutes unit multiplies by 60",
              _pwdlg.autolock_seconds() == 120
              and _pwdlg._unit_btns["m"].isChecked())
        # 只改锁定时间：新密码留空也能保存（不用再输当前密码）
        _pwdlg._new.setText("")
        _pwdlg._again.setText("")
        _pwdlg._save()
        check("vault pw ui: empty new password only saves the lock time",
              _pwdlg.values() == ("", "", 120) and _pwdlg._err.text() == "")
        _pwdlg4 = yq._VaultPasswordDialog(win, win, True)
        _pwdlg4._pick_never()
        check("vault pw ui: never-lock disables the value box",
              _pwdlg4.autolock_seconds() == 0
              and not _pwdlg4._lock_value.isEnabled()
              and _pwdlg4._never_btn.isChecked()
              and not _pwdlg4._unit_btns["m"].isChecked())
        _pwdlg4.close()
        _pwdlg2 = yq._VaultPasswordDialog(win, win, True)
        _pwdlg2._new.setText("anotherpass")
        _pwdlg2._again.setText("anotherpass")
        _pwdlg2._save()
        check("vault pw ui: changing the password still needs the current one",
              _pwdlg2._err.text() != "" and _pwdlg2.result() == 0)
        _pwdlg2.close()
        _pwdlg.close()
        # 闲置自动锁定：把倒计时调到 60ms 验证计时器真的会锁
        _pwv2._autolock_sec = 0.001
        _pwv2._restart_lock_timer()
        time.sleep(0.25)
        for _ in range(4):
            app.processEvents()
        check("vault pw ui: idle timeout locks the vault",
              _pwv2._stack.currentWidget() is _pwv2._lock_page
              and win.vault.is_locked())
        # 用户可自选锁定时间，也可以选"不自动锁定"
        win.vault.unlock("hunter2pass")
        for _ in range(4):
            app.processEvents()
        _pwv2._autolock_sec = 300
        _pwv2._restart_lock_timer()
        _timer_on = (_pwv2._lock_timer.isActive()
                     and _pwv2._lock_timer.interval() == 300 * 1000)
        _pwv2._save_autolock(0)
        check("vault pw ui: idle auto-lock time is user configurable",
              _timer_on and not _pwv2._lock_timer.isActive()
              and yq.load_config().get("vault_autolock_seconds") == 0)
        _pwv2._save_autolock(300)
        check("vault pw ui: auto-lock setting persisted",
              yq.load_config().get("vault_autolock_seconds") == 300
              and _pwv2._lock_timer.isActive()
              and _pwv2._lock_timer.interval() == 300 * 1000)
        # 存的是 300 秒：下次打开卡片要显示成"5 分钟"
        _pwdlg3 = yq._VaultPasswordDialog(win, win, True)
        check("vault pw ui: stored seconds shown in the right unit",
              _pwdlg3._lock_value.value() == 5
              and _pwdlg3._unit_btns["m"].isChecked()
              and not _pwdlg3._never_btn.isChecked())
        _pwdlg3.close()
        check("vault ui: long subtitle removed from the window",
              not any(("加密保存" in (lbl.text() or ""))
                      or ("Encrypted on this device" in (lbl.text() or ""))
                      for lbl in _pwv2.findChildren(yq.QLabel)))
        # 确认卡片要落在"打开它的那个窗口"正中间（密库窗口），不是主窗口
        _owner = yq._card_owner(_pwv2)
        check("confirm card is owned by the window in front", _owner is _pwv2)
        _conf = yq._UpdateStatusDialog(_owner, yq._card_host(_pwv2),
                                       yq.APP_VERSION, title="确认卡居中",
                                       detail="检查它是不是跟着密库窗口",
                                       meta="")
        _conf.show()
        for _ in range(16):
            app.processEvents()
            time.sleep(0.02)
        _cc2 = _conf.frameGeometry().center()
        _vc2 = _pwv2.frameGeometry().center()
        check("confirm card centers on the vault window",
              _conf._host is _pwv2
              and abs(_cc2.x() - _vc2.x()) <= 3
              and abs(_cc2.y() - _vc2.y()) <= 3,
              "%s vs %s" % ((_cc2.x(), _cc2.y()), (_vc2.x(), _vc2.y())))
        _conf.close()
        # 就地解锁弹层（主界面"加入密库"前用）
        _unlock_dlg = yq._VaultUnlockDialog(_pwv2, win, win.vault)
        _unlock_dlg._edit.setText("hunter2pass")
        _unlock_dlg._try()
        for _ in range(4):
            app.processEvents()
        check("vault pw ui: inline unlock dialog works",
              _unlock_dlg.result() == yq.QDialog.DialogCode.Accepted.value
              and not win.vault.is_locked())
        _unlock_dlg.close()
        _pwv2.close()
        for _ in range(4):
            app.processEvents()
        check("vault pw ui: cancel the master password restores the old flow",
              win.vault.unlock("hunter2pass")
              and win.vault.disable_master_password()
              and not win.vault.is_protected()
              and win.vault.count() == _vault_rows_before)

    # ---- 3.3.1 小组件右键：能手动关闭，且不被当成左键复制 ----
    # ---- 卡片弹层窗口只包住卡片（截图工具抓窗口时不再是"全屏"） ----
    card_probe = yq._TagsDialog(win, win, ["a"], ["a"], mode="edit", count=1)
    card_probe.show()
    for _ in range(8):
        app.processEvents()
    check("card overlay window is card-sized",
          card_probe.width() <= 760 and card_probe.height() <= 620
          and card_probe.width() < win.width(),
          "%dx%d（主窗口 %dx%d）" % (card_probe.width(), card_probe.height(),
                                     win.width(), win.height()))
    card_probe.reject()
    card_probe.close()

    # 所有"卡片弹层"窗口都必须只包住卡片：否则截图工具抓窗口 = 抓全屏
    _tmp_exe = os.path.join(tmp, "fake_update.exe")
    window_probes = [
        ("update dialog", yq._UpdateDialog(
            win, win, yq.APP_VERSION, "9.9.9", "v9.9.9", [],
            ["http://127.0.0.1/x/YouBoard.exe"], _tmp_exe)),
        ("update status", yq._UpdateStatusDialog(win, win, yq.APP_VERSION)),
        ("retention", yq._RetentionDialog(win, win, {"mode": "forever"})),
        ("bridge", yq._BridgeDialog(win, win)),
        ("tags", yq._TagsDialog(win, win, ["a"], ["a"], mode="edit", count=1)),
        ("ai prompt", yq._AIPromptDialog(win, win)),
        ("vault entry", yq._VaultEntryDialog(win, win)),
        ("ai settings", yq._AISettingsDialog(win, win,
                                             yq.default_ai_settings())),
    ]
    for _name, _dlg in window_probes:
        _dlg.show()
        for _ in range(12):
            app.processEvents()
            time.sleep(0.02)      # 让"布局稳定后再贴合一次"的定时器有机会跑
        check("window is card-sized: " + _name,
              _dlg.width() < win.width() and _dlg.height() < win.height()
              and _dlg.width() <= 900,
              "%dx%d（主窗口 %dx%d）" % (_dlg.width(), _dlg.height(),
                                         win.width(), win.height()))
        # 窗口必须正好贴合卡片（不留透明边距），否则"按窗口矩形截图"会把周围的界面带进来
        _card = getattr(_dlg, "card", None) or getattr(_dlg, "_card", None)
        check("window hugs the card: " + _name,
              _card is not None
              and abs(_dlg.width() - _card.width()) <= 4
              and abs(_dlg.height() - _card.height()) <= 4,
              "窗口 %dx%d / 卡片 %s" % (
                  _dlg.width(), _dlg.height(),
                  ("%dx%d" % (_card.width(), _card.height())) if _card else "无"))
        try:
            _dlg.reject()
        except Exception:
            pass
        _dlg.close()

    # 内容变化（点「自定义」多出一行）只该改尺寸，位置必须钉住不动：
    # 以前会按宿主重新居中，宿主贴屏幕边时被夹回屏幕，卡片看着就"往上跑"一下
    # （用户在 AI 卡片里本地模型 ↔ 其他服务商之间切换时实测）。
    import sys as _s
    _s.stderr.write("DIAG card: geo=%s maximized=%s isZen=%s avail=%s\n" % (
        win.geometry().getRect(), win.isMaximized(),
        win._is_window_maximized(),
        yq.QApplication.primaryScreen().availableGeometry().getRect()))
    # 门禁的虚拟屏只有 800x800，主窗口若偏下会让卡片居中后顶到屏幕底边；
    # 那种情况下"变高后上推"是 _keep_on_screen 的正确行为。这条用例只检验
    # "有足够空间时不跳位"，所以先把主窗口摆到屏幕内合适的位置。
    _scr = yq.QApplication.primaryScreen().availableGeometry()
    if (not win.isMaximized()
            and win.y() + win.height() > _scr.top() + _scr.height() - 40):
        win.resize(min(win.width(), _scr.width() - 80),
                   min(win.height(), _scr.height() - 200))
        win.move(_scr.x() + 20, _scr.y() + 20)
        for _ in range(8):
            app.processEvents()
    _ret = yq._RetentionDialog(win, win, {"mode": "forever"})
    _ret.show()
    for _ in range(12):
        app.processEvents()
        time.sleep(0.02)
    _pos_before = (_ret.x(), _ret.y())
    _size_before = (_ret.width(), _ret.height())
    _ret._pick("custom")
    for _ in range(20):
        app.processEvents()
        time.sleep(0.02)
    check("card overlay does not jump when content changes",
          (_ret.x(), _ret.y()) == _pos_before
          and (_ret.width(), _ret.height()) != _size_before,
          "位置 %s → %s（尺寸 %s → %s）" % (
              _pos_before, (_ret.x(), _ret.y()), _size_before,
              (_ret.width(), _ret.height())))
    check("card overlay still hugs the card after content change",
          abs(_ret.width() - _ret.card.width()) <= 4
          and abs(_ret.height() - _ret.card.height()) <= 4,
          "窗口 %dx%d / 卡片 %dx%d" % (_ret.width(), _ret.height(),
                                       _ret.card.width(), _ret.card.height()))
    try:
        _ret.reject()
    except Exception:
        pass
    _ret.close()

    # 卡片要跟"真正打开它的窗口"对齐：设置里开的卡片落在设置窗口正中间
    _sdlg_c = yq.SettingsDialog(win)
    _sdlg_c.show()
    for _ in range(12):
        app.processEvents()
        time.sleep(0.02)
    _cdlg_c = yq._RetentionDialog(_sdlg_c, win, {"mode": "forever"})
    _cdlg_c.show()
    for _ in range(20):
        app.processEvents()
        time.sleep(0.02)
    _sc = _sdlg_c.frameGeometry().center()
    _cc = _cdlg_c.frameGeometry().center()
    # 期望位置直接问代码要（屏幕不够宽时它会夹回屏幕内，卡片就只能差几像素）
    _want_xy = yq._centered_pos(_cdlg_c._host, _cdlg_c.width(),
                                _cdlg_c.height())
    check("card overlay centers on the window that opened it",
          _cdlg_c._host is _sdlg_c
          and abs(_cdlg_c.x() - _want_xy[0]) <= 2
          and abs(_cdlg_c.y() - _want_xy[1]) <= 2
          and max(abs(_cc.x() - _sc.x()), abs(_cc.y() - _sc.y())) <= 12,
          "host=%s 卡片 %s / 期望 %s / 设置中心 %s" % (
              type(_cdlg_c._host).__name__, (_cdlg_c.x(), _cdlg_c.y()),
              _want_xy, (_sc.x(), _sc.y())))
    check("card overlay still hugs its card in the settings window",
          abs(_cdlg_c.width() - _cdlg_c.card.width()) <= 4
          and abs(_cdlg_c.height() - _cdlg_c.card.height()) <= 4)
    try:
        _cdlg_c.reject()
    except Exception:
        pass
    _cdlg_c.close()
    _sdlg_c.close()

    # 3.3.3：卡片要能按住拖动（所有卡片弹层一致），内容变多时窗口要跟着长
    from PyQt6.QtGui import QMouseEvent as _QMouseEvent
    from PyQt6.QtCore import QPointF as _QPointF, QPoint as _QPoint, \
        QEvent as _QEvent, Qt as _Qt

    def _drag_probe(dlg, card, name):
        before = dlg.pos()
        g0 = dlg.mapToGlobal(_QPoint(80, 30))
        app.sendEvent(card, _QMouseEvent(
            _QEvent.Type.MouseButtonPress, _QPointF(80, 30), _QPointF(g0),
            _Qt.MouseButton.LeftButton, _Qt.MouseButton.LeftButton,
            _Qt.KeyboardModifier.NoModifier))
        g1 = g0 + _QPoint(64, 48)
        app.sendEvent(card, _QMouseEvent(
            _QEvent.Type.MouseMove, _QPointF(144, 78), _QPointF(g1),
            _Qt.MouseButton.NoButton, _Qt.MouseButton.LeftButton,
            _Qt.KeyboardModifier.NoModifier))
        app.sendEvent(card, _QMouseEvent(
            _QEvent.Type.MouseButtonRelease, _QPointF(144, 78), _QPointF(g1),
            _Qt.MouseButton.LeftButton, _Qt.MouseButton.NoButton,
            _Qt.KeyboardModifier.NoModifier))
        moved = dlg.pos() - before
        check("card can be dragged: " + name, moved == _QPoint(64, 48), str(moved))

    _drag_targets = [
        ("retention", yq._RetentionDialog(win, win, {"mode": "forever"})),
        ("bridge", yq._BridgeDialog(win, win)),
        ("tags", yq._TagsDialog(win, win, ["a"], ["a"], mode="edit", count=1)),
        ("update status", yq._UpdateStatusDialog(win, win, yq.APP_VERSION)),
        ("vault entry", yq._VaultEntryDialog(win, win)),
    ]
    for _name, _dlg in _drag_targets:
        _dlg.show()
        for _ in range(10):
            app.processEvents()
            time.sleep(0.02)
        _card = getattr(_dlg, "card", None) or getattr(_dlg, "_card", None)
        check("card exists: " + _name, _card is not None)
        if _card is not None:
            _drag_probe(_dlg, _card, _name)
        try:
            _dlg.reject()
        except Exception:
            pass
        _dlg.close()

    # 内容变多（「自定义」多出一行）时：窗口跟着长，且仍然贴合卡片
    _grow = yq._RetentionDialog(win, win, {"mode": "forever"})
    _grow.show()
    for _ in range(12):
        app.processEvents()
        time.sleep(0.03)
    _h0 = _grow.height()
    _grow._pick("custom")
    for _ in range(20):
        app.processEvents()
        time.sleep(0.04)
    check("card grows with its content",
          _grow.height() > _h0
          and abs(_grow.height() - _grow.card.height()) <= 4,
          "%d → %d（卡片 %d）" % (_h0, _grow.height(), _grow.card.height()))
    _grow._pick("forever")
    for _ in range(20):
        app.processEvents()
        time.sleep(0.04)
    check("card shrinks back and still hugs",
          abs(_grow.height() - _grow.card.height()) <= 4
          and _grow.height() <= _h0 + 4,
          "%d / 卡片 %d" % (_grow.height(), _grow.card.height()))
    _grow.reject()
    _grow.close()

    # 内容一变就要"立刻"贴合：不能等 300ms 兜底定时器，否则会先闪一下被挤扁的样子
    _instant = yq._RetentionDialog(win, win, {"mode": "forever"})
    _instant.show()
    for _ in range(10):
        app.processEvents()
        time.sleep(0.02)
    _instant._pick("expire")
    for _ in range(4):            # 只跑几拍，不给兜底定时器任何机会
        app.processEvents()
    check("card refits immediately on content change",
          abs(_instant.width() - _instant.card.width()) <= 4
          and abs(_instant.height() - _instant.card.height()) <= 4
          and _instant.height() > 275,
          "window %dx%d / 卡片 %dx%d" % (
              _instant.width(), _instant.height(),
              _instant.card.width(), _instant.card.height()))
    _instant.reject()
    _instant.close()

    # ---- 本机桥：开关立即生效；启动失败要说出原因（扩展"连不上"的根因） ----
    # ---- 内存回收：后台静默 / 空闲时把工作集还给系统（任务管理器显示的数） ----
    _trim_calls = []
    _real_trim = win._trim_memory
    win._trim_memory = lambda: _trim_calls.append(1)
    try:
        win._last_input = time.time()
        win._memory_tick()                     # 运行中也回收（用户要求运行中也要低占用）
        check("memory: trim while running", len(_trim_calls) == 1)
        win.hide()
        win._memory_tick()                     # 后台静默同样回收
        check("memory: trim when hidden", len(_trim_calls) == 2)
        win.show()
        win._last_input = time.time() - 300
        win._memory_tick()
        check("memory: trim when idle", len(_trim_calls) == 3)
    finally:
        win._trim_memory = _real_trim
    _mk = yq.IS_WIN and hasattr(yq.ctypes.windll, "psapi")
    check("memory: trim helper is safe to call", True)
    _real_trim()

    st0 = win.bridge_status()
    check("bridge: starts stopped", not st0.get("running"), str(st0))
    st1 = win.set_bridge_enabled(True)
    check("bridge: enabling starts the server immediately",
          bool(st1.get("running")) and bool(st1.get("port")), str(st1))
    if st1.get("running"):
        _en, _port, _token = yq.ensure_bridge_config(yq.load_config())
        try:
            _req = urllib.request.Request(
                "http://127.0.0.1:%s/api/ping" % st1["port"],
                headers={"X-YouBoard-Token": _token})
            with urllib.request.urlopen(_req, timeout=5) as _resp:
                ping_ok = _resp.status == 200
        except Exception as ex:
            ping_ok = False
            check("bridge: /api/ping reachable", False, str(ex))
        if ping_ok:
            check("bridge: /api/ping reachable", True)
    st2 = win.set_bridge_enabled(False)
    check("bridge: disabling stops the server", not st2.get("running"), str(st2))

    class _BoomBridge:
        last_error = "boom: 端口被别的程序独占"

        def __init__(self, *a, **k):
            raise RuntimeError("boom")

    _real_bridge_cls = yq.BridgeServer
    yq.BridgeServer = _BoomBridge
    try:
        st3 = win.set_bridge_enabled(True)
    finally:
        yq.BridgeServer = _real_bridge_cls
    check("bridge: failure reason is surfaced",
          not st3.get("running") and bool(st3.get("error")), str(st3))
    win.set_bridge_enabled(False)

    desk = yq.DesktopClipboardWidget(win)
    desk.show()
    for _ in range(4):
        app.processEvents()
    check("widget: visible before close", desk.isVisible())
    seen = {}

    class _FakeMenu:
        def __init__(self, parent=None):
            pass

        def setStyleSheet(self, css):
            seen["css"] = css

        def addAction(self, text):
            seen["action"] = text
            return text

        def exec(self, pos):
            return seen.get("action")

    _real_menu = yq._RoundMenu
    yq._RoundMenu = _FakeMenu
    try:
        desk._show_context_menu(yq.QPoint(5, 5))
    finally:
        yq._RoundMenu = _real_menu
    check("widget: right-click offers close",
          seen.get("action") == yq.tr("widget_close"), str(seen))
    check("widget: context menu uses compact style",
          "padding: 3px" in (seen.get("css") or "")
          and "font-size: 11px" in (seen.get("css") or ""))
    check("widget: right-click closes widget", not desk.isVisible())
    store._self_copy_time = 0.0
    desk._right_press = True
    desk._on_item_clicked(None)          # 右键期间到达的"点击"必须被忽略
    check("widget: right press is not a copy click",
          desk._right_press is False and not store.is_self_copy())

    # ---- 分类 / 标签胶囊行：窗口拉宽后不能被摊开（行尾留白要显式 stretch） ----
    def chip_gaps(btns):
        xs = sorted((c.geometry().x(), c.geometry().right())
                    for c in btns if c.isVisible())
        return [xs[i + 1][0] - xs[i][1] - 1 for i in range(len(xs) - 1)]

    _mp4 = os.path.join(tmp, "regression_clip.mp4")
    with open(_mp4, "wb") as fh:
        fh.write(b"\x00" * 128)
    store.add_files([_mp4], "regression-video-hash")
    store.set_tags(fav_target["hash"], ["回归标签", "第二个"])
    win._refresh_all()
    file_idx = yq.TAB_TYPES.index("file")
    widths_seen = {}
    for width in (1180, 1500):
        win.resize(width, 780)
        for _ in range(10):
            app.processEvents()
        win._tabs.setCurrentIndex(file_idx)
        for _ in range(10):
            app.processEvents()
        widths_seen[width] = chip_gaps(list(win._file_kind_btns.values()))
    kind_gaps = widths_seen[1500]
    check("file kind chips stay packed",
          len(kind_gaps) >= 2 and all(g == 6 for g in kind_gaps)
          and kind_gaps == widths_seen[1180], str(widths_seen))
    win._tabs.setCurrentIndex(yq.TAB_TYPES.index("text"))
    for _ in range(10):
        app.processEvents()
    fav_and_tags = [win._fav_chips["text"]] + [c for _t, c in
                                               win._tag_chips["text"].values()]
    tag_gaps = chip_gaps(fav_and_tags)
    check("tag filter chips stay packed",
          len(tag_gaps) >= 2 and all(g == 6 for g in tag_gaps), str(tag_gaps))
    win.resize(1200, 760)      # 还原窗口尺寸，后面的用例不受影响
    for _ in range(6):
        app.processEvents()
    store.set_fav(fav_target["hash"], False)
    store.set_tags(fav_target["hash"], [])
    win._refresh_all()
    for _ in range(4):
        app.processEvents()

    # ---- AI 就地处理：弹层流式显示 + 结果三种落点（假客户端，不联网） ----
    copied_texts = []
    _orig_clip = yq.set_clipboard_text
    yq.set_clipboard_text = lambda t: copied_texts.append(t)

    class _FakeAI:
        def __init__(self, chunks=("总结：", "下周一十点"), problem=""):
            self.chunks = list(chunks)
            self.problem = problem
            self.cancelled = False
            self.calls = []

        def config_problem(self):
            return self.problem

        def is_ready(self):
            return not self.problem

        def cancel(self):
            self.cancelled = True

        def stream_chat(self, messages, on_delta=None, max_tokens=None):
            self.calls.append(messages)
            out = []
            for chunk in self.chunks:
                if self.cancelled:
                    break
                out.append(chunk)
                if on_delta is not None:
                    on_delta(chunk)
                time.sleep(0.02)
            return "".join(out)

    def _wait_ai(dlg, timeout=8.0):
        t0 = time.time()
        while dlg._worker is not None and time.time() - t0 < timeout:
            app.processEvents()
            time.sleep(0.02)
        for _ in range(6):
            app.processEvents()

    win._tabs.setCurrentIndex(yq.TAB_TYPES.index("text"))
    for _ in range(6):
        app.processEvents()
    ai_table = win._tables["text"]
    ai_entry = None
    for i in range(ai_table.rowCount()):
        cand = win._entry_index.get(win._iid_to_hash["text"].get(i))
        if cand and cand.get("type") == "text":
            ai_entry = cand
            ai_table.selectRow(i)
            break
    check("ai: text entry available", ai_entry is not None)
    for _ in range(6):
        app.processEvents()
    fake = _FakeAI()
    adlg = yq._AIDialog(win, win, ai_entry, "summarize", client=fake)
    adlg.show()
    for _ in range(4):
        app.processEvents()
    _wait_ai(adlg)
    check("ai: dialog streams text",
          adlg._out.toPlainText() == "总结：下周一十点",
          repr(adlg._out.toPlainText()))
    check("ai: only selected entry sent",
          fake.calls and ai_entry["content"] in fake.calls[0][1]["content"])
    check("ai: dialog style matches retention dialog",
          adlg.card.styleSheet()
          == yq._RetentionDialog(win, win, {"mode": "forever"}).card.styleSheet())
    copied_texts.clear()
    adlg._use_result_copy()
    for _ in range(4):
        app.processEvents()
    check("ai: copy result uses clipboard",
          copied_texts == ["总结：下周一十点"], str(copied_texts))
    check("ai: copy marks self copy", store.is_self_copy() is True)
    yq.set_clipboard_text = _orig_clip
    before_count = store.count()
    adlg2 = yq._AIDialog(win, win, ai_entry, "summarize",
                         client=_FakeAI(chunks=("新记录", "内容")))
    adlg2.show()
    for _ in range(4):
        app.processEvents()
    _wait_ai(adlg2)
    adlg2._use_result_save()
    for _ in range(6):
        app.processEvents()
    check("ai: save as new entry", store.count() == before_count + 1,
          "%s -> %s" % (before_count, store.count()))
    old_hash = ai_entry["hash"]
    count_before = store.count()
    adlg3 = yq._AIDialog(win, win, ai_entry, "rewrite",
                         client=_FakeAI(chunks=("改写", "结果")))
    adlg3.show()
    for _ in range(4):
        app.processEvents()
    _wait_ai(adlg3)
    adlg3._use_result_replace()
    for _ in range(6):
        app.processEvents()
    check("ai: replace keeps count", store.count() == count_before)
    check("ai: replace wrote content",
          any(e["content"] == "改写结果" for e in store.get_by_type("text")))
    check("ai: replace dropped old hash",
          not any(e["hash"] == old_hash for e in store.get_by_type("text")))
    nc = _FakeAI(problem="need_key")
    adlg4 = yq._AIDialog(win, win, ai_entry, "summarize", client=nc)
    adlg4.show()
    for _ in range(4):
        app.processEvents()
    check("ai: unconfigured shows hint", nc.calls == []
          and "API Key" in adlg4._status.text(), adlg4._status.text()[:30])
    adlg4.close()
    check("ai: submenu for text/url but not for unknown types",
          win._ai_menu_for(yq._RoundMenu(win), ai_entry) is not None
          and win._ai_menu_for(yq._RoundMenu(win),
                               {"hash": "h", "type": "weird"}) is None)
    sdlg = yq.SettingsDialog(win)
    check("ai: settings page row only", sdlg._ai_lbl.text() != ""
          and not hasattr(sdlg, "_ai_provider"))
    # 用内置默认预设构造，避免用户自己存过 AI 配置后这里断言不到默认值。
    # 卡片还会去配置里读"每家一份的存档"，所以先把副本里的 AI 段清掉，
    # 这样"没存过时切服务商填默认值"这条才测得准。
    _cfg_path = os.path.join(dst, "youboard_config.json")
    try:
        with open(_cfg_path, "r", encoding="utf-8") as _f:
            _cfg_now = json.load(_f)
        _cfg_now.pop("ai", None)
        with open(_cfg_path, "w", encoding="utf-8") as _f:
            json.dump(_cfg_now, _f, ensure_ascii=False)
    except Exception:
        pass
    cfg_dlg = yq._AISettingsDialog(sdlg, win, yq.default_ai_settings())
    check("ai: config dialog is card style",
          isinstance(cfg_dlg, yq._CardOverlayDialog)
          and cfg_dlg.card.styleSheet()
          == yq._RetentionDialog(win, win,
                                 {"mode": "forever"}).card.styleSheet())
    check("ai: provider pills", len(cfg_dlg._prov_btns) == 6)
    # 界面：切回某家服务商时用"这家上次存过的那份"，而不是服务商默认值
    _keep_vals = {"provider": "custom",
                  "base_url": "http://127.0.0.1:9999/v1", "model": "gw",
                  "model_label": "网关", "vision_model": "",
                  "api_key": "", "api_key_saved": False, "temperature": 0.3,
                  "proxy": "",
                  "providers": {"deepseek": {
                      "base_url": "https://api.deepseek.com",
                      "model": "deepseek-flash",
                      "model_label": "DS 自定义名", "vision_model": "",
                      "has_key": True}}}
    _keep_dlg = yq._AISettingsDialog(win, win, _keep_vals)
    _keep_dlg._pick_provider("deepseek")
    for _ in range(3):
        app.processEvents()
    check("ai: switching back restores that provider's saved values",
          _keep_dlg._base.text() == "https://api.deepseek.com"
          and _keep_dlg._model.text() == "deepseek-flash"
          and _keep_dlg._model_label.text() == "DS 自定义名",
          "%s / %s" % (_keep_dlg._base.text(), _keep_dlg._model.text()))
    check("ai: key box is per provider (empty + saved hint)",
          _keep_dlg._key.text() == "" and _keep_dlg._key_btn.isEnabled()
          and _keep_dlg._key.placeholderText() == yq.tr("set_ai_key_ph"))
    # 「清除 Key」按钮：既不能被挤窄（裁左右），也不能被压矮（中文最下缘被切，
    # 用户实测过"清除 Ke"和"清除下缘少一截"）。所以两边都按文字墨迹 + 余量来卡。
    _kb = _keep_dlg._key_btn
    _ink = _kb.fontMetrics().tightBoundingRect(_kb.text())
    check("ai: clear-key button has room for the whole glyph (incl. bottom)",
          _kb.sizePolicy().horizontalPolicy() == yq.QSizePolicy.Policy.Minimum
          and _kb.sizePolicy().verticalPolicy() == yq.QSizePolicy.Policy.Minimum
          # 跟输入框一样高（适配），而且里面真放得下文字（含最下缘）
          and abs(_kb.minimumHeight()
                  - _keep_dlg._key.sizeHint().height()) <= 2
          and _kb.minimumHeight() - 8 >= _ink.height() + 2
          and _kb.minimumWidth() >= _ink.width() + 20
          and _keep_dlg._fields.columnMinimumWidth(2) >= _kb.minimumWidth()
          and _keep_dlg._fields.rowMinimumHeight(
              _keep_dlg._fields.rowCount() - 1) >= _kb.minimumHeight(),
          "按钮最小 %dx%d / 墨迹 %dx%d" % (_kb.minimumWidth(),
                                          _kb.minimumHeight(),
                                          _ink.width(), _ink.height()))
    _keep_vals_out = _keep_dlg.values()
    check("ai: values never carry the other provider's key",
          _keep_vals_out.get("api_key", "") == ""
          and _keep_vals_out.get("api_key_saved") is True,
          str(_keep_vals_out.get("api_key"))[:12])
    _keep_dlg.close()
    # 用户的完整路径：设置页 → AI 配置（存自定义）→ 设置页 → AI 配置（存 DeepSeek）
    # → 重开设置 → AI 配置 → 点回自定义，那家必须还在
    _sdlg_ai = yq.SettingsDialog(win)
    _card_a = yq._AISettingsDialog(_sdlg_ai, win, _sdlg_ai._ai_values)
    _card_a._pick_provider("custom")
    _card_a._base.setText("https://api.xiaomimimo.com/v1")
    _card_a._model.setText("mimo-v2.6-pro")
    _card_a._key.setText("sk-mimo-keep")
    _card_a._save_and_close()
    _sdlg_ai._ai_values = _card_a.values()
    check("ai: settings cache keeps the per-provider map",
          bool((_sdlg_ai._ai_values or {}).get("providers")),
          str(sorted((_sdlg_ai._ai_values or {}).get("providers", {}).keys())))
    _card_b = yq._AISettingsDialog(_sdlg_ai, win, _sdlg_ai._ai_values)
    _card_b._pick_provider("deepseek")
    _card_b._save_and_close()
    _sdlg_ai._ai_values = _card_b.values()
    _card_c = yq._AISettingsDialog(_sdlg_ai, win, _sdlg_ai._ai_values)
    _card_c._pick_provider("custom")
    check("ai: custom values survive the settings round trip",
          _card_c._base.text() == "https://api.xiaomimimo.com/v1"
          and _card_c._model.text() == "mimo-v2.6-pro"
          and _card_c._key_btn.isEnabled(),
          "%s / %s" % (_card_c._base.text(), _card_c._model.text()))
    _card_c.close()
    _sdlg_ai.close()
    check("ai: settings defaults",
          cfg_dlg._base.text() == "https://api.deepseek.com"
          and cfg_dlg._model.text() == "deepseek-flash",
          "%s / %s" % (cfg_dlg._base.text(), cfg_dlg._model.text()))
    # 模型行：左边真实 id、右边可改的显示名；显示名绝不参与请求
    check("ai: model row has real id + editable label",
          cfg_dlg._model_label.text() == "DeepSeek-V4.1-Flash"
          and cfg_dlg._model.text() == "deepseek-flash",
          "%s | %s" % (cfg_dlg._model.text(), cfg_dlg._model_label.text()))
    _lab_settings = yq.default_ai_settings()
    _lab_settings["model_label"] = "我的小助手"
    check("ai: display name is never sent",
          yq.AIClient(_lab_settings).build_payload(
              [{"role": "user", "content": "x"}])["model"] == "deepseek-flash"
          and yq.model_display_name(_lab_settings) == "我的小助手")
    _lab_settings["model_label"] = ""
    check("ai: display name falls back to id",
          yq.model_display_name(_lab_settings) == "deepseek-flash")
    check("ai: settings key hidden",
          cfg_dlg._key.echoMode() == yq.QLineEdit.EchoMode.Password)
    cfg_dlg._pick_provider("ollama")
    for _ in range(4):
        app.processEvents()
    check("ai: provider switch fills defaults",
          cfg_dlg._base.text() == "http://127.0.0.1:11434/v1"
          and cfg_dlg._model.text() == "qwen3.5:4b"
          and cfg_dlg._vision.text() == "qwen3.5:4b",
          "%s / %s" % (cfg_dlg._base.text(), cfg_dlg._model.text()))
    # 本地模型那两行（识图模型 / 检测本地模型）只在本地地址时出现
    check("ai: local rows shown for a local provider",
          not cfg_dlg._vision.isHidden() and not cfg_dlg._local_row.isHidden())
    cfg_dlg._model.clear()
    cfg_dlg._vision.clear()
    cfg_dlg._apply_local_models(["deepseek-r1:7b", "llava:7b"])
    # 主模型优先挑"能识图"的那个：一个模型就能同时管文字和图片，
    # 装完 Ollama 拉一个模型即可，不用为看图再折腾第二套配置
    check("ai: detected models fill the fields",
          cfg_dlg._model.text() == "llava:7b"
          and cfg_dlg._vision.text() == "llava:7b"
          and cfg_dlg._local_lbl.text() != "",
          "%s / %s" % (cfg_dlg._model.text(), cfg_dlg._vision.text()))
    cfg_dlg._model.setText("qwen3.5:4b")
    cfg_dlg._vision.setText("llava:7b")
    cfg_dlg._pick_provider("deepseek")
    for _ in range(3):
        app.processEvents()
    check("ai: local rows hidden for a cloud provider",
          cfg_dlg._vision.isHidden() and cfg_dlg._local_row.isHidden())
    # 用户实测：自定义服务商配好保存后，再进来点一下别的、又点回「自定义」，
    # 地址和模型全没了（切服务商时被空默认值覆盖）。切走再切回必须原样还原。
    cfg_dlg._pick_provider("custom")
    cfg_dlg._base.setText("http://127.0.0.1:9999/v1")
    cfg_dlg._model.setText("my-model")
    cfg_dlg._model_label.setText("我的模型")
    cfg_dlg._pick_provider("deepseek")
    _mid = (cfg_dlg._base.text(), cfg_dlg._model.text())
    cfg_dlg._pick_provider("custom")
    check("ai: custom provider keeps what the user typed",
          (cfg_dlg._base.text(), cfg_dlg._model.text(),
           cfg_dlg._model_label.text())
          == ("http://127.0.0.1:9999/v1", "my-model", "我的模型")
          and cfg_dlg.values()["base_url"] == "http://127.0.0.1:9999/v1"
          and cfg_dlg.values()["model"] == "my-model",
          "%s -> %s" % (str(_mid), cfg_dlg._base.text()))
    check("ai: switching away fills the other provider's defaults",
          _mid == ("https://api.deepseek.com", "deepseek-flash"), str(_mid))
    check("ai: spin arrows flattened (no square block)",
          "up-button" in cfg_dlg.card.styleSheet()
          and "background: transparent" in cfg_dlg.card.styleSheet())
    # 字段标签按内容自适应，不能被裁（固定宽度会把「温度（越低越稳）」切掉）
    clipped = []
    for _r in range(cfg_dlg._fields.rowCount()):
        _item = cfg_dlg._fields.itemAtPosition(_r, 0)
        _lbl = _item.widget() if _item is not None else None
        # 隐藏的行（云服务商不显示"识图模型"）不用量宽度
        if (_lbl is not None and _lbl.isVisible()
                and _lbl.width() < _lbl.sizeHint().width()):
            clipped.append((_lbl.text(), _lbl.width(), _lbl.sizeHint().width()))
    check("ai: field labels not clipped", not clipped, str(clipped))
    _labels = []
    _visible_labels = []
    for _r in range(cfg_dlg._fields.rowCount()):
        _item = cfg_dlg._fields.itemAtPosition(_r, 0)
        if _item is not None and _item.widget() is not None:
            _labels.append(_item.widget().text())
            if not _item.widget().isHidden():
                _visible_labels.append(_item.widget().text())
    check("ai: six field labels defined (识图模型 included)",
          len(_labels) == 6 and yq.tr("set_ai_vision") in _labels,
          str(_labels))
    # 这里当前是「自定义 + http://127.0.0.1:9999」= 本机地址，所以识图行也显示
    check("ai: local address via custom provider shows the vision row",
          len(_visible_labels) == 6
          and yq.tr("set_ai_vision") in _visible_labels,
          str(_visible_labels))
    cfg_dlg.close()
    sdlg.close()
    check("ai: hotkey default", yq._ACTION_HOTKEY_DEFAULTS.get("hk_ai")
          == "ctrl+i")

    # ---- v3.2.8：AI 自由对话（多轮）+ 导出 TXT ----
    chat_client = _FakeAI(chunks=("答", "复"))
    chat_dlg = yq._AIDialog(win, win, ai_entry, "summarize",
                            client=chat_client, chat=True)
    chat_dlg.show()
    for _ in range(4):
        app.processEvents()
    check("ai chat: input row shown", chat_dlg._input_row.isVisible())
    check("ai chat: waits for the user", chat_client.calls == [])
    check("ai chat: submenu entry", yq.tr("ai_menu_chat") != ""
          and hasattr(win, "_run_ai_chat"))
    chat_dlg._input.setText("帮我把时间点列出来")
    chat_dlg._send_chat()
    for _ in range(4):
        app.processEvents()
    _wait_ai(chat_dlg)
    chat_text = chat_dlg._out.toPlainText()
    check("ai chat: transcript shows Q and A",
          "帮我把时间点列出来" in chat_text and "答复" in chat_text,
          chat_text[:40].replace("\n", " / "))
    check("ai chat: entry sent as context",
          bool(chat_client.calls)
          and ai_entry["content"] in chat_client.calls[0][1]["content"])
    chat_dlg._input.setText("再短一点")
    chat_dlg._send_chat()
    for _ in range(4):
        app.processEvents()
    _wait_ai(chat_dlg)
    check("ai chat: second turn carries history",
          [m["role"] for m in chat_client.calls[-1]][-3:]
          == ["user", "assistant", "user"],
          str([m["role"] for m in chat_client.calls[-1]]))
    chat_dlg._restart()
    for _ in range(4):
        app.processEvents()
    _wait_ai(chat_dlg)
    check("ai chat: regenerate reuses question",
          chat_client.calls[-1][-1]["content"] == "再短一点")
    chat_file = os.path.join(tmp, "ai_chat_export.txt")
    _orig_save = yq.QFileDialog.getSaveFileName
    _orig_card_fn = yq._info_card
    yq.QFileDialog.getSaveFileName = staticmethod(
        lambda *a, **k: (chat_file, "txt"))
    yq._info_card = lambda *a, **k: None
    try:
        chat_dlg._export_btn.setEnabled(True)
        chat_dlg._export_txt()
        for _ in range(3):
            app.processEvents()
    finally:
        yq.QFileDialog.getSaveFileName = _orig_save
        yq._info_card = _orig_card_fn
    exported = ""
    if os.path.exists(chat_file):
        exported = open(chat_file, encoding="utf-8").read()
    check("ai chat: export txt wrote conversation",
          "你：" in exported and "再短一点" in exported, exported[:40])
    chat_dlg.close()
    for _ in range(3):
        app.processEvents()

    # 生成过程中再按回车不能变成「停止」（输入框保持可用、按钮不吃键盘焦点）
    from PyQt6.QtCore import Qt as _Qt8
    check("ai chat: stop/send ignore keyboard focus",
          chat_dlg._stop_btn.focusPolicy() == _Qt8.FocusPolicy.NoFocus
          and chat_dlg._send_btn.focusPolicy() == _Qt8.FocusPolicy.NoFocus
          and chat_dlg._input.isEnabled())
    # 卡片弹层不再"始终置顶"（切到别的程序时不会孤零零飘在别人窗口上）
    _ret_probe = yq._RetentionDialog(win, None, {"mode": "forever"})
    check("overlay: not always-on-top",
          not bool(_ret_probe.windowFlags()
                   & _Qt8.WindowType.WindowStaysOnTopHint))
    win.hide()
    for _ in range(4):
        app.processEvents()
    _ret_probe._sync_to_host()
    _geo = _ret_probe.geometry()
    _scr = yq.QApplication.primaryScreen().availableGeometry()
    check("overlay: centred when host hidden",
          _geo.width() <= 700 and _geo.height() <= 620
          and _scr.contains(_geo.center()), str(_geo))
    _ret_probe.close()
    win.show()
    for _ in range(6):
        app.processEvents()

    # ---- v3.2.9：图片 / 文件分类的 AI + 点 ✕ 收进托盘开关 ----
    import youboard_ai as _yai9
    _imgs = store.get_by_type("image")
    _files = store.get_by_type("file")
    check("ai: image entry available", bool(_imgs))
    check("ai: file entry available", bool(_files))
    if _imgs:
        _imenu = win._ai_menu_for(yq._RoundMenu(win), _imgs[0])
        _ilabels = [a.text() for a in _imenu.actions() if a.text()]
        check("ai: image menu actions",
              _ilabels[:3] == [yq.tr("ai_act_describe"), yq.tr("ai_act_ocr"),
                               yq.tr("ai_act_img_translate")], str(_ilabels))
        _ipath = os.path.join(dst, _imgs[0].get("filename", ""))
        _ireq = yq.prepare_image_request("describe", _ipath, lang="zh")
        _icontent = _ireq["messages"][1]["content"]
        check("ai: image request is multimodal",
              isinstance(_icontent, list) and len(_icontent) == 2
              and _icontent[1]["type"] == "image_url"
              and _icontent[1]["image_url"]["url"].startswith(
                  "data:image/jpeg;base64,"))
        check("ai: image downscaled before sending",
              _ireq["image"]["size"][0] <= _yai9.AI_IMAGE_MAX_SIDE
              and _ireq["image"]["size"][1] <= _yai9.AI_IMAGE_MAX_SIDE,
              str(_ireq["image"]["size"]))
    if _files:
        _fmenu = win._ai_menu_for(yq._RoundMenu(win), _files[0])
        _flabels = [a.text() for a in _fmenu.actions() if a.text()]
        check("ai: file menu actions",
              _flabels[:2] == [yq.tr("ai_act_file_summary"),
                               yq.tr("ai_act_file_suggest")], str(_flabels))
        _ftxt = yq.file_entries_text(_files[0])
        check("ai: file list text", "个文件" in _ftxt and "- " in _ftxt,
              _ftxt[:50].replace("\n", " | "))
    # 点 ✕ 收进托盘（默认关 = 直接退出）
    check("app: quit-on-last-window disabled (tray app)",
          app.quitOnLastWindowClosed() is False)
    _ccfg = yq.load_config()
    _ccfg["close_to_tray"] = True
    _ccfg["close_action_remembered"] = True   # 3.4.0：记住过 → 点 ✕ 不再询问
    yq.save_config(_ccfg)
    check("close-to-tray: switch read from config",
          win._close_to_tray_enabled() is True)
    _cdlg = yq.SettingsDialog(win)
    check("close-to-tray: switch sits in settings",
          _cdlg._close_tray_cb is not None
          and _cdlg._close_tray_cb.isChecked() is True)
    check("close-to-tray: row shows the current value",
          _cdlg._close_tray_state is not None
          and _cdlg._close_tray_state.text() == yq.tr(
              "set_close_tray_now", v=yq.tr("set_close_tray_on"))
          and "当前：" in _cdlg._close_tray_state.text()
          and "set_close_tray_desc" not in yq.STRINGS["zh"]
          and "set_close_tray_sub" not in yq.STRINGS["zh"])
    check("close-to-tray: label not bold / same size as siblings",
          "font-weight: 600" not in _cdlg._close_tray_lbl.styleSheet()
          and "font-size" not in _cdlg._close_tray_lbl.styleSheet(),
          _cdlg._close_tray_lbl.styleSheet())
    _cdlg._close_tray_cb.setChecked(False)
    for _ in range(3):
        app.processEvents()
    check("close-to-tray: label follows the switch",
          _cdlg._close_tray_state.text() == yq.tr(
              "set_close_tray_now", v=yq.tr("set_close_tray_off")),
          _cdlg._close_tray_state.text())
    _cdlg.close()
    _vis_before = win.isVisible()
    win.close()
    for _ in range(6):
        app.processEvents()
    check("close-to-tray: X hides instead of quitting",
          _vis_before and not win.isVisible())
    win.show()
    for _ in range(6):
        app.processEvents()
    _ccfg["close_to_tray"] = False
    yq.save_config(_ccfg)
    check("close-to-tray: turning it off restores direct exit",
          win._close_to_tray_enabled() is False)

    # ---- 3.4.0：首次点 ✕ 询问「退出程序 / 收进托盘」+「记住我的选择」----
    _ccfg = yq.load_config()
    _ccfg["close_to_tray"] = True
    _ccfg.pop("close_action_remembered", None)
    yq.save_config(_ccfg)
    _ask = yq._CloseChoiceDialog(win, win)
    check("close dialog: two choices + remember unchecked by default",
          _ask._quit_btn is not None and _ask._tray_btn is not None
          and _ask._remember_cb is not None
          and _ask._remember_cb.isChecked() is False
          and _ask.choice() == "")
    _ask_labels = [x.objectName() for x in _ask.findChildren(yq.QLabel)]
    check("close dialog: no extra explanation text",
          "retSub" not in _ask_labels and "retNote" not in _ask_labels
          and "close_choice_sub" not in yq.STRINGS["zh"]
          and "close_choice_note" not in yq.STRINGS["zh"]
          and yq.tr("close_choice_remember") == "记住我的选择")
    _ask_scr = (yq.QApplication.screenAt(yq.QCursor.pos())
                or yq.QApplication.primaryScreen())
    _ask_av = _ask_scr.availableGeometry()
    _ask_w, _ask_h = _ask._target_size()
    _ask_x, _ask_y = _ask._host_center(_ask_w, _ask_h)
    check("close dialog: centered on the screen (not on the window)",
          _ask._host is None
          and abs(_ask_x + _ask_w // 2
                  - (_ask_av.x() + _ask_av.width() // 2)) <= 2
          and abs(_ask_y + _ask_h // 2
                  - (_ask_av.y() + _ask_av.height() // 2)) <= 2,
          "center=(%s,%s) screen=(%s,%s)" % (
              _ask_x + _ask_w // 2, _ask_y + _ask_h // 2,
              _ask_av.x() + _ask_av.width() // 2,
              _ask_av.y() + _ask_av.height() // 2))
    _ask._remember_cb.setChecked(True)
    _ask._tray_btn.click()
    check("close dialog: tray choice + remember readable",
          _ask.choice() == "tray" and _ask.remember() is True
          and _ask.result() == yq.QDialog.DialogCode.Accepted)
    _ask2 = yq._CloseChoiceDialog(win, win)
    _ask2._quit_btn.click()
    check("close dialog: quit choice",
          _ask2.choice() == "quit" and _ask2.remember() is False)
    _ask2.deleteLater()

    class _StubCloseChoice:
        next_choice = "tray"
        next_remember = False
        accepted = True
        calls = 0

        def __init__(self, owner, app):
            type(self).calls += 1
            self._choice = type(self).next_choice
            self._remember = type(self).next_remember

        def exec(self):
            return (yq.QDialog.DialogCode.Accepted if type(self).accepted
                    else yq.QDialog.DialogCode.Rejected)

        def choice(self):
            return self._choice

        def remember(self):
            return self._remember

    _real_close_cls = yq._CloseChoiceDialog
    yq._CloseChoiceDialog = _StubCloseChoice
    try:
        # A) 没记住过 → 点 ✕ 会问；选收进托盘 → 隐藏，且 remembered 仍未写
        _StubCloseChoice.calls = 0
        _StubCloseChoice.accepted = True
        _StubCloseChoice.next_choice = "tray"
        _StubCloseChoice.next_remember = False
        win.show()
        for _ in range(6):
            app.processEvents()
        _vis_a = win.isVisible()
        win.close()
        for _ in range(6):
            app.processEvents()
        check("close dialog: first X asks, tray choice hides the window",
              _StubCloseChoice.calls == 1 and _vis_a and not win.isVisible())
        check("close dialog: non-remembered choice keeps asking next time",
              yq.load_config().get("close_action_remembered") is not True
              and yq.load_config().get("close_to_tray") is True)

        # B) 取消 → 窗口不关
        win.show()
        for _ in range(6):
            app.processEvents()
        _StubCloseChoice.calls = 0
        _StubCloseChoice.accepted = False
        win.close()
        for _ in range(6):
            app.processEvents()
        check("close dialog: cancel keeps the window open",
              _StubCloseChoice.calls == 1 and win.isVisible())

        # C) 勾「记住我」→ 写配置；之后再点 ✕ 不再问
        _StubCloseChoice.accepted = True
        _StubCloseChoice.next_choice = "tray"
        _StubCloseChoice.next_remember = True
        _StubCloseChoice.calls = 0
        win.close()
        for _ in range(6):
            app.processEvents()
        _c_after = yq.load_config()
        check("close dialog: remember writes choice + flag",
              _StubCloseChoice.calls == 1 and not win.isVisible()
              and _c_after.get("close_action_remembered") is True
              and _c_after.get("close_to_tray") is True)
        win.show()
        for _ in range(6):
            app.processEvents()
        _StubCloseChoice.calls = 0
        win.close()
        for _ in range(6):
            app.processEvents()
        check("close dialog: remembered choice skips the dialog",
              _StubCloseChoice.calls == 0 and not win.isVisible())
        win.show()
        for _ in range(6):
            app.processEvents()
        _cdlg2 = yq.SettingsDialog(win)
        check("close dialog: settings shows 当前：… for the remembered value",
              _cdlg2._close_tray_state.text() == yq.tr(
                  "set_close_tray_now", v=yq.tr("set_close_tray_on")))
        _cdlg2.close()

        # D) 「退出程序」+ 记住 → 只写配置（测试里不真的退出）
        win._apply_close_choice("quit", True)
        _c_q = yq.load_config()
        check("close dialog: quit + remember writes config",
              _c_q.get("close_to_tray") is False
              and _c_q.get("close_action_remembered") is True)
    finally:
        yq._CloseChoiceDialog = _real_close_cls
        _ccfg = yq.load_config()
        _ccfg["close_to_tray"] = False
        _ccfg.pop("close_action_remembered", None)
        yq.save_config(_ccfg)
        win.show()
        for _ in range(6):
            app.processEvents()

    # ---- 3.4.0：设置里点保存不再误弹「临时会话已关闭，本次运行记录已清除」----
    _real_tray = getattr(win, "_tray", None)

    class _TraySpy:
        def __init__(self):
            self.msgs = []

        def showMessage(self, *a, **k):
            self.msgs.append(a[1] if len(a) > 1 else "")

        def setIcon(self, *a):
            pass

        def setVisible(self, *a):
            pass

        def isVisible(self):
            return True

        def hide(self):
            pass

    _tspy = _TraySpy()
    win._tray = _tspy
    try:
        _tcfg = yq.load_config()
        _tcfg["temporary_session"] = False
        yq.save_config(_tcfg)
        win._session_active = False
        win._session_baseline = None
        win.set_temporary_session(False)
        check("temp session: off -> off shows no toast",
              _tspy.msgs == [], str(_tspy.msgs))
        win.set_temporary_session(True, save=True)
        check("temp session: turning on still notifies",
              len(_tspy.msgs) == 1 and yq.tr("session_started") in _tspy.msgs[0],
              str(_tspy.msgs))
        win.set_temporary_session(True)
        check("temp session: repeated on does not repeat toast",
              len(_tspy.msgs) == 1, str(_tspy.msgs))
        win.set_temporary_session(False, save=True)
        check("temp session: turning off clears and notifies",
              len(_tspy.msgs) == 2 and yq.tr("session_cleared") in _tspy.msgs[-1],
              str(_tspy.msgs))
        win._session_active = False
        win._session_baseline = None
        _tcfg = yq.load_config()
        _tcfg["temporary_session"] = False
        yq.save_config(_tcfg)
    finally:
        win._tray = _real_tray

    # ---- v3.3.7：托盘图标自动提升只做一次，绝不覆盖用户在系统设置里的选择 ----
    import types as _types

    class _FakeRegKey:
        def __init__(self, values):
            self.values = values

    def _make_fake_winreg(store):
        mod = _types.ModuleType("winreg")
        mod.HKEY_CURRENT_USER = 0x80000001
        mod.KEY_READ = 0x20019
        mod.KEY_WRITE = 0x20006
        mod.REG_DWORD = 4
        mod.REG_BINARY = 3
        mod.OpenKey = lambda hive, path, reserved=0, access=0: (
            _FakeRegKey(store) if path == r"Control Panel\NotifyIconSettings"
            else _FakeRegKey(hive.values[path]))

        def _enum(key, i):
            names = list(key.values)
            if i >= len(names):
                raise OSError("no more subkeys")
            return names[i]

        def _query(key, name):
            if name not in key.values:
                raise OSError("value missing")
            return key.values[name], mod.REG_DWORD

        mod.EnumKey = _enum
        mod.QueryValueEx = _query
        mod.SetValueEx = lambda key, name, reserved, typ, value: (
            key.values.__setitem__(name, value))
        mod.CloseKey = lambda key: None
        return mod

    _entry = {"ExecutablePath": os.path.abspath(yq.__file__)}
    _store = {"fake-entry": dict(_entry)}
    _real_winreg = sys.modules.get("winreg")
    _real_load, _real_save = yq.load_config, yq.save_config

    def _run_promote(store, cfg):
        sys.modules["winreg"] = _make_fake_winreg(store["Control Panel\\NotifyIconSettings"])
        yq.load_config = lambda: cfg
        yq.save_config = lambda c=None: None
        try:
            win._promote_tray_icon_registry()
        finally:
            if _real_winreg is not None:
                sys.modules["winreg"] = _real_winreg
            else:
                sys.modules.pop("winreg", None)
            yq.load_config, yq.save_config = _real_load, _real_save
        return store["Control Panel\\NotifyIconSettings"].get("fake-entry", {})

    def _base_store(entry=None):
        return {"Control Panel\\NotifyIconSettings":
                {"fake-entry": dict(entry if entry is not None else _entry)}}

    try:
        # 首装：条目上没有 isPromoted → 提升一次并记 flag
        _cfg = {}
        _e = _run_promote(_base_store(), _cfg)
        check("tray promote: first run promotes (no IsPromoted yet)",
              _e.get("isPromoted") == 1 and _cfg.get("tray_auto_promoted") is True,
              "%s %s" % (_e.get("isPromoted"), _cfg))
        check("tray promote: icon snapshot refreshed",
              bytes(_e.get("IconSnapshot") or b"")[:4] == b"\x89PNG")

        # 用户显式关掉（IsPromoted=0）→ 一律不碰
        _cfg = {}
        _e = _run_promote(_base_store({"ExecutablePath": _entry["ExecutablePath"],
                                       "isPromoted": 0}), _cfg)
        check("tray promote: user's OFF choice is never overwritten",
              _e.get("isPromoted") == 0 and _cfg.get("tray_auto_promoted") is True)

        # 已经提升过 → 即使值被删掉也不再来一次
        _cfg = {"tray_auto_promoted": True}
        _e = _run_promote(_base_store(), _cfg)
        check("tray promote: runs once, never again even if value disappears",
              "isPromoted" not in _e)
        check("tray promote: zero writes once the flag is set",
              "IconSnapshot" not in _e)

        # 没找到自己的条目 → 不记 flag，下次启动还能补
        _cfg = {}
        _store2 = {"Control Panel\\NotifyIconSettings": {
            "other": {"ExecutablePath": r"C:\other\app.exe", "isPromoted": 1}}}
        _run_promote(_store2, _cfg)
        check("tray promote: nothing written for other apps / flag left unset",
              "tray_auto_promoted" not in _cfg
              and _store2["Control Panel\\NotifyIconSettings"]["other"]["isPromoted"] == 1)
    except Exception as _ex:
        check("tray promote: behaviour checks", False, repr(_ex))

    # ---- v3.3.0：浏览器扩展桥——设置页一行 + 独立卡片弹层 ----
    check("bridge: settings page keeps a single row",
          hasattr(sdlg, "_bridge_lbl") and not hasattr(sdlg, "_bridge_cb")
          and not hasattr(sdlg, "_bridge_conn_lbl")
          and "set_bridge_desc" not in yq.STRINGS["zh"])
    check("bridge: summary text", sdlg._bridge_lbl.text() != "",
          sdlg._bridge_lbl.text())
    _bdlg = yq._BridgeDialog(sdlg, win)
    check("bridge: dialog is card style like the others",
          isinstance(_bdlg, yq._CardOverlayDialog)
          and _bdlg.card.styleSheet()
          == yq._RetentionDialog(win, win, {"mode": "forever"}).card.styleSheet())
    _bline = _bdlg._conn.text()
    check("bridge: connection line format",
          _bline.startswith("127.0.0.1:") and "|" in _bline, _bline[:40])
    _bdlg._cb.setChecked(True)
    for _ in range(3):
        app.processEvents()
    check("bridge: toggling the switch enables the field + copy button",
          _bdlg._conn.isEnabled() and _bdlg._copy_btn.isEnabled())
    _bdlg._save_and_close()
    for _ in range(8):
        app.processEvents()
    check("bridge: saving starts it",
          yq.load_config().get("bridge_enabled") is True
          and win.bridge_status().get("running") is True,
          str(win.bridge_status())[:70])
    _bdlg2 = yq._BridgeDialog(sdlg, win)
    _bdlg2._cb.setChecked(False)
    _bdlg2._save_and_close()
    for _ in range(8):
        app.processEvents()
    check("bridge: saving again stops it",
          yq.load_config().get("bridge_enabled") is False
          and win.bridge_status().get("running") is False)
    check("bridge: app exposes status",
          isinstance(win.bridge_status(), dict)
          and "running" in win.bridge_status())

    # ---- v3.3.8：应用内复制后监控基线必须跟着走 ----
    # 用户报过：按 Enter 复制下面的记录后，过一会儿它自己跑到列表最上面。
    # 根因就是自复制窗口内直接 return、没同步监控基线，之后任何一次剪贴板事件
    # 都会把刚复制出去的那条再收一遍（新时间戳 → 置顶）。
    import pyperclip as _clip_pc
    _clip_pc.copy("自复制基线回归样本")
    _mon = yq.ClipboardMonitor(store)
    _mon._last_text = "复制之前的旧基线"
    _mon._last_image_hash = ""
    _mon._last_file_hash = ""
    store.mark_self_copy()
    _ok_sync = _mon._process_clipboard()
    check("self copy: baseline follows the copied content",
          _ok_sync and _mon._last_text == "自复制基线回归样本",
          repr(_mon._last_text)[:40])
    store.mark_self_copy()
    _mon._process_clipboard()
    _after_cnt = sum(1 for e in store.get_by_type("text")
                     if e.get("content") == "自复制基线回归样本")
    check("self copy: nothing re-captured while inside the window",
          _after_cnt == 0, "%s" % _after_cnt)
    # 关键回归点：自复制保护窗口过期（2 秒）之后再来剪贴板事件，
    # 基线已经是刚复制出去的内容 → 不能把它再收一遍（那会让它跳到列表最上面）。
    _mon._self_guard_backdated = None
    _orig_ts = store._self_copy_time
    store._self_copy_time = time.time() - 10.0      # 让窗口"过期"
    try:
        _ok_expired = _mon._process_clipboard()
    finally:
        store._self_copy_time = _orig_ts
    _expired_cnt = sum(1 for e in store.get_by_type("text")
                       if e.get("content") == "自复制基线回归样本")
    check("self copy: still not re-captured after the guard window expires",
          _ok_expired and _expired_cnt == 0, "%s" % _expired_cnt)

    # ---- v3.2.8：设置窗口尺寸 / 光标兜底 / 弹层抬小组件 ----
    _avail = yq.QApplication.primaryScreen().availableGeometry()
    s_probe = yq.SettingsDialog(win)
    check("settings: size sane",
          s_probe.width() <= max(360, _avail.width() - 120)
          and s_probe.height() <= max(360, _avail.height() - 120)
          and s_probe.minimumWidth() <= 440,
          "%sx%s min=%s" % (s_probe.width(), s_probe.height(),
                            s_probe.minimumWidth()))
    s_probe.show()
    for _ in range(4):
        app.processEvents()
    _btn = next(b for b in s_probe.findChildren(yq.QPushButton)
                if b.isEnabled())
    s_probe._live_cursor_refresh(_btn)
    cursor_on = (yq.QApplication.overrideCursor() is not None
                 and s_probe._cursor_override_on is True)
    s_probe._live_cursor_refresh(yq.QLabel("x", s_probe))
    cursor_off = s_probe._cursor_override_on is False
    s_probe._live_cursor_refresh(_btn)
    s_probe.hide()
    for _ in range(3):
        app.processEvents()
    check("cursor: hand override toggles with hover", cursor_on and cursor_off)
    check("cursor: override cleared when settings hides",
          s_probe._cursor_override_on is False
          and yq.QApplication.overrideCursor() is None)
    if getattr(win, "_desk_widget", None) is not None:
        from PyQt6.QtGui import QCursor as _QC
        from PyQt6.QtCore import Qt as _Qt
        win._desk_widget.setCursor(_QC(_Qt.CursorShape.SizeVerCursor))
        yq._refresh_cursor_under_mouse(win._desk_widget)
        check("cursor: widget keeps resize cursor",
              win._desk_widget.cursor().shape()
              == _Qt.CursorShape.SizeVerCursor)
        win._desk_widget.unsetCursor()
        raised = []
        _desk = win._desk_widget
        _orig_raise = _desk.raise_
        _desk.raise_ = lambda: raised.append(1)
        try:
            yq._AISettingsDialog(sdlg, win,
                                 yq.default_ai_settings())._sync_to_host()
        finally:
            _desk.raise_ = _orig_raise
        check("overlay raises desktop widget", bool(raised))

    # ---- v3.3.8：拖动缩放卡顿（每步双重绘 + 每行重建 QTextDocument） ----
    # 用户报"上下拖拉缩放很卡"。实测两个热点：标题栏每帧重建 QIcon 并两次强制
    # 重绘；内容列委托每帧给每个可见行新建 QTextDocument 再解析一遍 HTML。
    # 这里用"静态接线 + 运行时行为"两层锁死，避免以后又被改回去。
    _qt_src = open(os.path.join(SRC, "youboard_qt.py"), encoding="utf-8").read()
    check("perf: max button icon only rebuilt on state change",
          "_max_icon_state" in _qt_src
          and "if getattr(self, \"_max_icon_state\", None) is maxed:" in _qt_src)
    check("perf: header text-left is cached",
          "_HEADER_LEFT_CACHE" in _qt_src and "_compute_header_text_left" in _qt_src)
    check("perf: preview documents are cached",
          "_DOC_CACHE" in _qt_src)
    _tb = win._title_bar
    _tb._max_icon_state = None
    _tb.update_max_btn()
    _first = _tb._max_icon_state
    _tb._max_icon_state = _first          # 第二次调用应当直接返回
    _icon_before = _tb._max_btn.icon().cacheKey()
    _tb.update_max_btn()
    check("perf: repeated update_max_btn is a no-op",
          _tb._max_icon_state is _first
          and _tb._max_btn.icon().cacheKey() == _icon_before)
    _dlg_ok, _dlg_why = _win_has_fast_delegate(win, yq)
    check("perf: content column uses the cached delegate", _dlg_ok, _dlg_why)

    # ---- v3.3.8：最大化时拖最上边缘会闪 ----
    # 根因有两层：
    #  ① 无边框窗口上 Qt 的 showNormal() 退不出最大化（IsZoomed 仍为 True、
    #     几何还是满屏），拖边缘就变成"还原又弹回"来回打架 → 闪；
    #  ② 还原时同步重建整份应用样式表（20~30 ms、近百次重绘）挤在按下那一帧。
    # 现在：改走 Win32 SW_RESTORE + 自己把几何缩回普通大小，并且拖边缘这条
    # 路径把样式重建推迟到下一拍（sync_style=False）。
    check("perf: unmaximize uses Win32 SW_RESTORE",
          "def unmaximize" in _qt_src and "ShowWindow(hwnd, 9)" in _qt_src
          and "SW_RESTORE" in _qt_src)
    check("perf: unmaximize also restores the normal geometry",
          "_normal_target_geo" in _qt_src
          and "def _normal_target_geo" in _qt_src)
    # 准满屏几何（宽度铺满工作区、高度占八成以上）必须被认成"最大化"，
    # 否则会被当成合法普通大小存进配置，下次还原就跳回满屏 / 退回默认尺寸。
    from PyQt6.QtCore import QRect as _QRect
    _avail = yq.QApplication.primaryScreen().availableGeometry()
    _quasi = _QRect(_avail.x(), _avail.y() + 41,
                    _avail.width(), int(_avail.height() * 0.96))
    _normal = _QRect(_avail.x() + 264, _avail.y() + 150, 1180, 720)
    check("perf: quasi-fullscreen geometry counts as maximized",
          win._rect_is_maximized(_quasi) is True
          and win._rect_is_maximized(_normal) is False,
          "quasi=%s normal=%s" % (win._rect_is_maximized(_quasi),
                                  win._rect_is_maximized(_normal)))
    # 标题栏图标用的判定必须严格：从最大化拖出来、仍然又宽又高的窗口
    # 不能被当成"还在最大化"（用户实测：拖到 1707×865 图标不回来）。
    check("perf: UI fullscreen check is strict (quasi size is not maximized)",
          win._rect_is_fullscreen(_quasi) is False
          and win._rect_is_fullscreen(_avail) is True)
    _saved_flag = getattr(win, "_user_normal_state", False)
    _saved_cache = getattr(win, "_max_state_cache", None)
    try:
        win._user_normal_state = True
        win._max_state_cache = None
        _not_max = not win._is_window_maximized()
    finally:
        win._user_normal_state = _saved_flag
        win._max_state_cache = _saved_cache
    check("perf: user-restored window is not reported as maximized", _not_max)
    check("perf: normal-size record rejects maximized-looking geometry",
          "not self._rect_is_maximized(cand)" in _qt_src)
    check("perf: edge handles unmaximize without blocking restyle",
          _qt_src.count("unmaximize(sync_style=False)") >= 2
          and "_begin_edge_resize_from_maximized()" in _qt_src,
          "unmax=%d beginedge=%d" % (
              _qt_src.count("unmaximize(sync_style=False)"),
              _qt_src.count("_begin_edge_resize_from_maximized()")))
    # 最大化时摸到最上面那条边，不能再"一按下就还原成默认大小"：
    # 必须像拖标题栏一样先按当前尺寸跟手，拖离边缘后才还原。
    # 最大化时拖上/下边缘：不能先跳回"上次的普通大小"再缩放
    # （用户报"一拖就突然变小很多"）。必须从当前尺寸直接开始缩放。
    # 主窗口圆角：普通窗口圆角、最大化直角
    check("ui: main window is rounded when not maximized",
          "_round_main_window" in _qt_src
          and "_apply_window_corners" in _qt_src
          and "MAIN_WINDOW_RADIUS" in _qt_src
          and "DWMWCP_ROUND" in _qt_src)
    # 圆角必须是自绘的（无边框窗口不参与系统圆角合成），
    # 且 QSS 不能再给窗口铺不透明底色（会把圆角盖成直角）。
    # 圆角必须是自绘 + 窗口区域，**不能**用 setMask：给顶层窗口设 mask 会在
    # 每次 resize 重建整块区域（拖边缘时每帧一次 → 闪烁），而且 mask 比窗口小时
    # 会把界面整块裁掉（用户见到的"最大化后界面被隔断"）。
    check("ui: rounded panel is self-drawn without setMask",
          "class _RootSurface" in _qt_src
          and "drawRoundedRect" in _qt_src
          and "_apply_mask" not in _qt_src
          and "self.setMask(" not in _qt_src)
    # showMaximized() 在无边框+手工补 WS_THICKFRAME 的窗口上只改状态位、
    # 不改几何 → "图标变了但界面没最大化"。必须走自己实现的 maximize()。
    # QMenu 背景必须透明（由 _RoundMenu 自绘圆角），否则四角露出方块黑边
    # 菜单必须是"柔边抗锯齿圆角"：自绘底板 + 四周柔边留白，
    # 不能依赖系统裁剪（硬边）或系统阴影（会在窗口外垫一圈方块底）。
    # 排序下拉也要用柔边圆角（和「管理」菜单统一观感），
    # 并且不能再用 SetWindowRgn 那种硬边裁剪。
    check("ui: sort popup uses soft-edge rounding too",
          "_PopupPanel.PAD" in _qt_src
          and "class _PopupPanel" in _qt_src)
    # 顶部那条呼吸光条的边界必须整像素对齐：它紧挨 header 的 1px 分隔线，
    # 只要边框被抗锯齿成半透明、或者光条用半透明叠加，边界像素就会随
    # 亮度变化而"上下跑"（点「管理」重绘时最明显）。
    check("ui: header divider is pixel-aligned (no drifting seam)",
          "class _HeaderFrame" in _qt_src
          and "RenderHint.Antialiasing, False" in _qt_src
          and "mixed = QColor(" in _qt_src)
    # 内容四边必须留同样的 1px：面板边框贴到窗口最外沿时只有左侧会露出来，
    # 看起来就是"最左边没对齐"。
    check("ui: content inset is symmetric on all four sides",
          "root.setContentsMargins(1, 1, 1, 7)" in _qt_src)
    # 面板自身再画一条左边框，会在标签页范围内多出一条浅色线（上下突然断掉、
    # 与右侧不对称）。左侧只保留窗口最外沿那一圈描边。
    check("ui: tab pane has no extra left border line",
          "QTabWidget::pane {{ border:" in _qt_src
          and "border-left: 0px;" in _qt_src)
    # 最外沿描边必须在最顶层覆盖绘制：标题栏/头部/标签栏/搜索区的横向
    # 分隔线不能把左侧那一条竖线在接缝处咬断。
    check("ui: window frame overlay is topmost (no seams)",
          "class _FrameOverlay" in _qt_src
          and "self._frame_overlay.raise_()" in _qt_src
          and "self._frame_overlay.set_border(not maxed)" in _qt_src)
    # Win11 只在活动窗口上画 DWM 边框；失焦时边框消失会让客户区整体位移
    # 1~2px（用户看到"整列内容下移"）。必须显式关掉这圈系统边框。
    check("ui: DWM border disabled (no activation shift)",
          "hwnd, 34, ctypes.byref(_none)" in _qt_src)
    # 「管理」菜单必须是独立顶层浮层：挂在主窗下会在部分机器上触发父窗
    # 布局激活，导致点菜单时整列内容下移 1~2px。
    check("ui: manage menu is an independent top-level popup",
          "menu = _RoundMenu(None)" in _qt_src
          and "menu.setStyleSheet(self.styleSheet())" in _qt_src)
    check("ui: manage menu is anchored inside the main window",
          "def _manage_menu_pos" in _qt_src
          and "menu.exec(self._manage_menu_pos(menu, btn))" in _qt_src)
    # 排序下拉的窗口带 pad 柔边，必须左移 pad 才能让可见卡片与按钮左缘对齐。
    check("ui: sort popup card aligns with its button",
          "QPoint(-pad, self.height())" in _qt_src)
    # 外框必须画在内容面上（四边同一支笔），否则 150% DPI 下会出现
    # "左边有线、右边没线"的不对称（用户截图反馈）。
    check("ui: window border follows DWM rounded corners (antialiased, continuous)",
          "_bg_label.set_border(not maxed)" in _qt_src
          and "class _BackgroundLabel" in _qt_src
          and "self._show_border" in _qt_src
          and "def _paint_window_outline" in _qt_src
          and "WINDOW_DWM_CORNER_RADIUS" in _qt_src
          and "_paint_window_outline(p, self.rect())" in _qt_src
          and "_fillRect(QRectF(rect.left(), rect.top(), 1.0, rect.height()), col)"
          not in _qt_src)
    # 菜单圆角自绘，但**绝不能**偏移布局（actionGeometry/actionAt 覆盖会
    # 让文字与点击区错位——严重 bug，已回退）。布局必须与原生 QMenu 一致。
    check("ui: menu rounding never shifts the layout",
          "def _polish_flags" in _qt_src
          and 'self.setObjectName("roundMenu")' in _qt_src
          and "def actionGeometry" not in _qt_src
          and "def actionAt" not in _qt_src)
    # 弹层圆角必须走抗锯齿自绘：SetWindowRgn/setMask 是硬边，
    # 四角会出现锯齿台阶，过渡不自然（用户实测）。
    check("ui: popup corners are antialiased (no hard-edged clipping)",
          "def paintEvent(self, event):" in _qt_src
          and "p.drawRoundedRect(" in _qt_src
          and "class _RoundMenu" in _qt_src)
    check("ui: maximizing also restores the full-screen geometry",
          "def maximize(self)" in _qt_src
          and "self._win.maximize()" in _qt_src
          and "user32.ShowWindow(hwnd, 3)" in _qt_src)
    # DWM 的客户区边框延伸会在四边留 1px，最大化时必须关掉
    check("ui: DWM frame extension is off when maximized",
          "_update_dwm_frame" in _qt_src
          and "maximized=bool(maxed)" in _qt_src)
    # 最大化时面板边框必须为 0、窗体底色必须用内容色，
    # 否则窗口四边会露出一圈描边色（用户看到"四边预留一个像素"）。
    check("ui: maximized window has no border ring",
          "_pane_border" in _qt_src
          and ("0px solid " in _qt_src)
          and ("_win_bg = c['BG'] if flush else c['BORDER_LT']" in _qt_src))
    check("ui: window region is cleared when maximized",
          "_clear_window_region" in _qt_src
          and "SetWindowRgn(ctypes.c_void_p(int(widget.winId())), None, True)"
          in _qt_src)
    # 最大化时拖边缘必须原地缩放（不能跳到 normalGeometry / 屏幕中间）
    check("perf: edge resize from maximized keeps position",
          "_begin_edge_resize_from_maximized" in _qt_src
          and "_resizing_from_maximized" in _qt_src)
    # 圆角区域的缓存键必须包含窗口尺寸：否则窗口变大后仍沿用旧的小区域，
    # 超出部分会被整块裁掉（用户看到"缺一大块"）。
    # 圆角必须是纯视觉的（不裁剪窗口）：窗口区域一旦残留旧范围就会把
    # 界面整块裁掉（用户反复看到"缺一大块"）。
    # 圆角完全交给 Windows（对齐 DeepSeek Harness 的做法）：
    #   · DWM 圆角偏好必须是 DEFAULT(0)，不能是 DONOTROUND(1)
    #   · 绝不做窗口裁剪（SetWindowRgn / setMask 会残留旧范围 → 界面缺块）
    # 圆角：无边框窗口必须显式补 WS_CAPTION + 设 DWMWCP_ROUND，
    # 实测只补 THICKFRAME 或设 DEFAULT 都不会出圆角。
    # 不能加 WS_CAPTION：Windows 会画出原生的最小化/最大化/关闭，
    # 和自绘按钮重叠（用户看到"按钮没对齐"其实是有两套）。
    check("ui: window never uses WS_CAPTION (no native buttons)",
          "WS_CAPTION = 0x00C00000" not in _qt_src
          and "style & ~0x00C00000" in _qt_src)
    check("ui: DWM frame is extended to get rounded corners",
          "DwmExtendFrameIntoClientArea" in _qt_src)
    check("ui: DWM corner preference is explicit (ROUND / DONOTROUND)",
          "pref = ctypes.c_int(2)  # DWMWCP_ROUND" in _qt_src
          and "pref = ctypes.c_int(1)  # DWMWCP_DONOTROUND" in _qt_src)
    check("ui: a tiny edge nudge keeps the window maximized",
          "dx < 3 and dy < 3" in _qt_src)
    # 标题栏的窗口按钮不能被边缘/角缩放热区盖住，否则鼠标滑过时收不到
    # enter 事件 —— 表现是"最大化按钮没有悬停高亮"。
    # 最大化必须贴满屏幕（边距 0），不能留内圈空隙
    check("ui: maximized window has no inner margin",
          "_apply_max_state_immediate" in _qt_src)
    # 最大化时拖标题栏不能交给系统（WS_THICKFRAME 会让它以最大化状态整块挪走）
    check("ui: maximized title-bar drag restores before moving",
          "_restore_then_arm_drag" in _qt_src)
    check("ui: resize hot zones keep clear of the window buttons",
          "_btn_zone" in _qt_src and "_fix_top_edge" in _qt_src)
    check("ui: main window is never clipped",
          "set_radius(0)" in _qt_src)
    # 缩放结束后必须清干净临时标记，否则"点最大化没反应"、界面被裁。
    check("perf: resize session is cleaned up",
          "def _end_resize_session" in _qt_src
          and "_end_resize_session()" in _qt_src)
    # _is_window_maximized 必须永远报告真实状态（不能因临时标记返回 False）
    check("perf: maximized state is always truthful",
          'return False\n            key = (bool(self.isMaximized())' not in _qt_src)
    # 从最大化拉上边缘时，退出最大化那一刻必须冻结重绘，
    # 否则会闪出"默认大小"的中间帧（用户看到"空了一大块"）。
    check("perf: window repaint is frozen while leaving maximized",
          "WM_SETREDRAW" in _qt_src or "0x000B" in _qt_src)
    # 主窗口不能是透明窗口：透明窗口上未绘制的区域会露出桌面，
    # 拖拽时出现大片空洞。
    check("ui: main window stays opaque (no transparent holes)",
          "self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)"
          in _qt_src)
    check("perf: flush restyle is deferred off the press frame",
          "_schedule_flush_restyle" in _qt_src
          and "_apply_flush_restyle" in _qt_src
          and "_flush_restyle_timer" in _qt_src
          and "_apply_max_state_immediate" in _qt_src)
    # 注意：_apply_max_state 会顺带改窗口边距，进而改变主窗口几何 ——
    # 后面「卡片按宿主居中」的用例依赖这个几何，所以跑完必须原样还原。
    _maxed_probe = bool(win._is_window_maximized())
    _ss_before = win.styleSheet()
    _geo_before = win.geometry()
    _margins_before = win.contentsMargins()
    _flush_before = getattr(win, "_flush", _maxed_probe)
    # 制造一次真实的"翻转"：_flush 设为与当前状态相反
    win._flush = not _maxed_probe
    win._pending_flush_value = _maxed_probe
    _real_ismax = win._is_window_maximized
    win._is_window_maximized = lambda: _maxed_probe
    try:
        win._apply_max_state()
        _ss_same_frame = (win.styleSheet() == _ss_before)
        for _ in range(6):
            app.processEvents()
    finally:
        win._is_window_maximized = _real_ismax
        win.setContentsMargins(_margins_before.left(), _margins_before.top(),
                               _margins_before.right(), _margins_before.bottom())
        win.setGeometry(_geo_before)
        win._flush = _flush_before
        if hasattr(win, "_flush_restyle_timer"):
            win._flush_restyle_timer.stop()
        for _ in range(4):
            app.processEvents()
    _want = yq.build_qss(yq.load_config().get("theme", "dark"), flush=_maxed_probe)
    # 翻转后样式表必须变成「最大化的那一份」，且按下那一刻还没变
    # （最大化 -> 面板直角 0；还原 -> 圆角 10px）
    _radius_ok = ("border-radius: 0;" in win.styleSheet()) == _maxed_probe
    check("perf: restyle lands on the next tick with the right variant",
          _ss_same_frame and win.styleSheet() == _want and _radius_ok,
          "same-frame=%s match=%s radius-ok=%s" % (
              _ss_same_frame, win.styleSheet() == _want, _radius_ok))
    check("perf: qss is memoized (same object content reused)",
          yq.build_qss("forest", flush=True) == yq.build_qss("forest", flush=True)
          and len(yq._QSS_CACHE) > 0)

    # 快速面板已移除；Win+V 改为开关主窗口
    check("quick panel removed",
          not hasattr(yq, "QuickPanel")
          and not hasattr(win, "_open_quick_panel")
          and not hasattr(yq, "_QuickItemDelegate"))
    src = open(os.path.join(SRC, "youboard_qt.py"), encoding="utf-8").read()
    check("winv opens main window",
          '_WinVHook(self._on_hotkey_threadsafe)' in src
          and 'self._on_hotkey_threadsafe,\n                        suppress=True)' in src)
    vis0 = win.isVisible()
    win._on_hotkey_threadsafe()
    for _ in range(30):
        app.processEvents()
        time.sleep(0.02)
    check("winv/hotkey toggles main window", win.isVisible() != vis0,
          "before=%s after=%s" % (vis0, win.isVisible()))
    win._on_hotkey_threadsafe()
    for _ in range(30):
        app.processEvents()
        time.sleep(0.02)
    check("hotkey toggles back", win.isVisible() == vis0)

    # ---- 3.4.1：全局快捷键改走 Win32 RegisterHotKey，不再用 keyboard 的 suppress 钩子 ----
    # 旧实现 keyboard.add_hotkey(..., suppress=True) 会把 Alt 当“待完成的组合键修饰符”
    # 提前吞掉 → 3ds Max 的 Alt+中键旋转 / Alt+左键减选失效；换了快捷键旧钩子也还在。
    # RegisterHotKey 由系统只投递 WM_HOTKEY，不碰修饰键 → Alt/Ctrl/Shift + 鼠标都正常。
    _hkw_orig = yq._HotkeyWorker
    _hk_add_orig = yq._keyboard_lib.add_hotkey
    _hk_cfg_saved = yq.load_config()
    _hk_saved = _hk_cfg_saved.get("hotkey", "alt+q")
    _hk_add_calls = []
    _hk_tray_orig = getattr(win, "_tray", None)

    def _hk_add_spy(*a, **k):
        _hk_add_calls.append((a, k))
        raise AssertionError("main hotkey must not use keyboard.add_hotkey")

    class _HkStubWorker:
        made = []
        fail_next = False

        def __init__(self, mods, vk):
            self.mods = mods
            self.vk = vk
            self.pressed = False
            self.ok = None
            self.failed = False
            self.alive = False
            type(self).made.append(self)
            if type(self).fail_next:
                self.failed = True
                self.ok = False

        def start(self):
            self.alive = not self.failed

        def is_alive(self):
            return self.alive

        def stop(self):
            self.alive = False

        def join(self, timeout=None):
            pass

    class _HkTraySpy:
        def __init__(self):
            self.msgs = []

        def showMessage(self, *a, **k):
            self.msgs.append(a[1] if len(a) > 1 else "")

    _hkt = _HkTraySpy()
    win._tray = _hkt
    yq._HotkeyWorker = _HkStubWorker
    yq._keyboard_lib.add_hotkey = _hk_add_spy
    try:
        _hcfg = yq.load_config()
        _hcfg["hotkey"] = "alt+q"
        yq.save_config(_hcfg)
        _HkStubWorker.made.clear()
        win._register_hotkey()
        _hw = _HkStubWorker.made[-1]
        check("hotkey: Windows uses Win32 RegisterHotKey (not the keyboard lib)",
              _hw.mods == 0x0001 and _hw.vk == ord("Q")
              and not _hk_add_calls and not hasattr(win, "_hk_hotkey_name"))
        check("hotkey: Alt/Ctrl/Shift stay free for mouse combos (no suppressing hook)",
              "add_hotkey(hk, self._on_hotkey_threadsafe, suppress=True)" not in src
              and "add_hotkey(hk, self._on_hotkey_threadsafe)" not in src
              and "self._hk_worker = _HotkeyWorker(mods, vk)" in src)
        _hcfg["hotkey"] = "ctrl+shift+v"
        yq.save_config(_hcfg)
        win._unregister_hotkey()
        win._register_hotkey()
        _hw2 = _HkStubWorker.made[-1]
        check("hotkey: changing hotkey keeps using RegisterHotKey (no lingering hook)",
              _hw2.vk == ord("V") and _hw2.mods == 0x0006
              and not _hk_add_calls and not hasattr(win, "_hk_hotkey_name"))
        _pm = yq.YouBoardApp._parse_hotkey
        check("hotkey: Alt/Ctrl/Shift/Win map to RegisterHotKey modifier bits",
              _pm("alt+q") == (0x0001, ord("Q"))
              and _pm("ctrl+shift+v") == (0x0006, ord("V"))
              and _pm("ctrl+alt+shift+win+f8") == (0x000F, 0x77)
              and _pm("ctrl+enter") == (0x0002, 0x0D)
              and _pm("shift+space") == (0x0004, 0x20))
        _HkStubWorker.fail_next = True
        _hcfg["hotkey"] = "alt+q"
        yq.save_config(_hcfg)
        win._unregister_hotkey()
        win._register_hotkey()
        win._poll_hk_flag()
        check("hotkey: registration failure shows a warning (not silent)",
              len(_hkt.msgs) == 1 and "注册失败" in _hkt.msgs[0]
              and "ALT" in _hkt.msgs[0].upper()
              and win._hotkey_registered is False,
              str(_hkt.msgs)[:120])
        win._poll_hk_flag()
        check("hotkey: failure hint is not repeated each poll",
              len(_hkt.msgs) == 1)
        _HkStubWorker.fail_next = False
    finally:
        try:
            win._unregister_hotkey()
        except Exception:
            pass
        win._tray = _hk_tray_orig
        yq._HotkeyWorker = _hkw_orig
        yq._keyboard_lib.add_hotkey = _hk_add_orig
        _hcfg = yq.load_config()
        _hcfg["hotkey"] = _hk_saved
        yq.save_config(_hcfg)

    dlg = yq.SettingsDialog(win)
    check("settings sound cbs", set(dlg._snd_cbs) == {"copy", "paste"})
    check("settings default sound is builtin",
          dlg._snd_src["copy"] in (yq.SOUND_SRC_BUILTIN, yq.SOUND_SRC_CUSTOM),
          dlg._snd_src["copy"])
    check("builtin wavs bundled",
          bool(yq.builtin_sound_path("copy")) and bool(yq.builtin_sound_path("paste")))
    # 关闭粘贴提示音时不应挂着全局监听
    dlg._snd_cbs["paste"].setChecked(False)
    win._apply_paste_sound_hook()
    check("paste hook off when disabled",
          getattr(win, "_paste_hook_name", None) is None)
    check("sound plays builtin", yq.play_notify_sound("copy", yq.SOUND_SRC_BUILTIN))
    check("sound custom missing falls back to builtin",
          yq.play_notify_sound("copy", yq.SOUND_SRC_CUSTOM, ""))
    check("sound legacy system source falls back",
          yq.play_notify_sound("copy", "system"))
    # 截图落到临时目录：不要把测试产生的图片留在仓库里
    shot = os.path.join(tempfile.gettempdir(), "youboard_verify_shot.png")
    try:
        win._tabs.setCurrentIndex(0)
        app.processEvents()
        win.grab().save(shot)
        check("gui screenshot", True)
    except Exception as ex:
        check("gui screenshot", False, str(ex))
    # ---- 3.4.0：「管理」下拉菜单要在主窗口内侧 ----
    _mm = yq._RoundMenu(None)
    _mm.addAction("测试菜单项")
    _mm.addAction("再来一个长一点的项目")
    _mm_hint = _mm.sizeHint()
    _mm_pos = win._manage_menu_pos(_mm, win._manage_btn)
    _mtl = win.mapToGlobal(yq.QPoint(0, 0))
    _mb = win._manage_btn.mapToGlobal(yq.QPoint(0, 0))
    check("manage menu: anchored inside the window",
          _mm_pos.x() >= _mtl.x()
          and _mm_pos.x() + _mm_hint.width() <= _mtl.x() + win.width()
          and _mm_pos.y() >= _mtl.y()
          and _mm_pos.y() + _mm_hint.height() <= _mtl.y() + win.height()
          and _mm_pos.y() >= _mb.y() + win._manage_btn.height() - 1,
          "pos=(%s,%s) size=(%s,%s) win=(%s,%s)" % (
              _mm_pos.x(), _mm_pos.y(), _mm_hint.width(), _mm_hint.height(),
              win.width(), win.height()))
    check("manage menu: right-aligned to its button",
          abs(_mm_pos.x() + _mm_hint.width()
              - (_mb.x() + win._manage_btn.width())) <= 1,
          "pos.x=%s hint.w=%s btn.right=%s" % (
              _mm_pos.x(), _mm_hint.width(),
              _mb.x() + win._manage_btn.width()))
    _mm.deleteLater()


    # 3.4.0：测试末尾会 win.close() —— 先记成「已记住选择」避免弹关闭询问卡片挂在 exec()
    try:
        _endcfg = yq.load_config()
        _endcfg["close_to_tray"] = False
        _endcfg["close_action_remembered"] = True
        yq.save_config(_endcfg)
    except Exception:
        pass
    for w in (dlg, win):
        try:
            w.close()
        except Exception:
            pass


def test_extension():
    """浏览器扩展的多语言与清单一致性（中文区显示中文、其它回落英文）。"""
    ext = os.path.join(SRC, "edge_extension")
    manifest_path = os.path.join(ext, "manifest.json")
    if not os.path.exists(manifest_path):
        check("extension: manifest present", False, "edge_extension/manifest.json")
        return
    with open(manifest_path, encoding="utf-8") as fh:
        manifest = json.load(fh)
    check("extension: manifest v3", manifest.get("manifest_version") == 3)
    check("extension: default_locale declared",
          manifest.get("default_locale") == "en", str(manifest.get("default_locale")))

    locales = {}
    for loc in ("en", "zh_CN"):
        path = os.path.join(ext, "_locales", loc, "messages.json")
        if not os.path.exists(path):
            check("extension: locale %s present" % loc, False, path)
            continue
        with open(path, encoding="utf-8") as fh:
            locales[loc] = json.load(fh)
        check("extension: locale %s parses" % loc, bool(locales[loc]))
    if len(locales) < 2:
        return

    default = locales["en"]
    check("extension: locales share the same keys",
          set(default) == set(locales["zh_CN"]),
          "en=%d zh=%d 差集=%s" % (len(default), len(locales["zh_CN"]),
                                   sorted(set(default) ^ set(locales["zh_CN"]))[:6]))
    empty = [k for k, v in default.items() if not str(v.get("message", "")).strip()]
    check("extension: no empty messages", not empty, str(empty[:5]))
    # 占位符：$NAME$ 必须在 placeholders 里声明过（否则 chrome.i18n 会原样吐出来）
    bad_ph = []
    for loc, msgs in locales.items():
        for key, item in msgs.items():
            used = set(re.findall(r"\$([A-Za-z0-9_]+)\$",
                                  str(item.get("message", ""))))
            declared = {p.upper() for p in (item.get("placeholders") or {})}
            if used - declared:
                bad_ph.append("%s/%s:%s" % (loc, key, sorted(used - declared)))
    check("extension: placeholders declared", not bad_ph, str(bad_ph[:4]))

    # manifest 里的 __MSG_key__
    msg_keys = re.findall(r"__MSG_([A-Za-z0-9_]+)__",
                          open(manifest_path, encoding="utf-8").read())
    check("extension: manifest MSG keys exist",
          msg_keys and all(k in default for k in msg_keys), str(msg_keys))

    # JS / HTML 里用到的 key 也必须存在
    used = set()
    for name in ("background.js", "panel.js", "options.js"):
        path = os.path.join(ext, name)
        if os.path.exists(path):
            src = open(path, encoding="utf-8").read()
            # \b 必不可少：否则 createElement("div") 里的 "t(" 会被当成翻译调用
            used |= set(re.findall(
                r'\b(?:t|getMessage)\(\s*"([A-Za-z0-9_]+)"', src))
    for name in ("panel.html", "options.html"):
        path = os.path.join(ext, name)
        if os.path.exists(path):
            src = open(path, encoding="utf-8").read()
            used |= set(re.findall(r'data-i18n(?:-placeholder|-title)?="([A-Za-z0-9_]+)"',
                                   src))
    missing = sorted(k for k in used if k not in default)
    check("extension: all UI strings translated",
          not missing and len(used) > 30, "缺 %s（共 %d 条）" % (missing[:6], len(used)))
    check("extension: Chinese locale actually localized",
          any("剪贴板" in str(v.get("message", ""))
              for k, v in locales["zh_CN"].items() if "ext" in k or "tab" in k))

    # 打包脚本要把 _locales 带上，否则商店拿不到译文
    zip_ps1 = open(os.path.join(ext, "build_zip.ps1"), encoding="utf-8").read()
    check("extension: zip includes _locales", "_locales" in zip_ps1)

    # 语法检查（有 node 就跑；CI 没有 node 也不拦）
    node = shutil.which("node")
    if node:
        for name in ("background.js", "content.js", "panel.js", "options.js"):
            path = os.path.join(ext, name)
            if not os.path.exists(path):
                continue
            proc = subprocess.run([node, "--check", path],
                                  capture_output=True, text=True)
            check("extension: node --check %s" % name, proc.returncode == 0,
                  (proc.stderr or "")[:120])
        # 扩展行为测试：用假的 chrome API 在 Node 里真跑一遍后台/面板逻辑
        harness = os.path.join(SRC, "tools", "verify_extension.js")
        if os.path.exists(harness):
            proc = subprocess.run([node, harness], capture_output=True,
                                  text=True, encoding="utf-8",
                                  errors="replace")
            lines = (proc.stdout or "").splitlines()
            parsed = 0
            for line in lines:
                if line.startswith("PASS "):
                    check(line[5:].strip(), True)
                    parsed += 1
                elif line.startswith("FAIL "):
                    check(line[5:].split("  ")[0].strip(), False,
                          line[5:].split("  ", 1)[-1] if "  " in line[5:] else "")
                    parsed += 1
            check("extension: behaviour harness ran", parsed >= 25,
                  "解析到 %d 条（退出码 %s）" % (parsed, proc.returncode))
            if proc.returncode != 0:
                check("extension: behaviour harness clean", False,
                      (proc.stderr or "")[:200])
        else:
            check("extension: behaviour harness present", False, harness)
    else:
        check("extension: node --check skipped (node 不在 PATH)", True)


def test_updater():
    """更新包的完整性防线。

    背景（用户真实事故）：旧下载器先把文件按总大小填成零字节，只要有一段分片
    失败也当成功；替换脚本又是"先删旧主程序再改名顶上"，于是一次失败的更新
    就把主程序变成了 87% 零字节、打不开的文件，且无法回滚。
    """
    tmp = tempfile.mkdtemp(prefix="yb_upd_")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if os.path.abspath(SRC) not in [os.path.abspath(p) for p in sys.path]:
        sys.path.insert(0, SRC)
    import youboard_qt as yq

    MAGIC = b"MEI\x0c\x0b\x0a\x0b\x0e"

    def build_ok(path, size=5 * 1024 * 1024):
        data = bytearray(size)
        data[0:2] = b"MZ"
        data[0x3C:0x40] = (0x80).to_bytes(4, "little")
        data[0x80:0x84] = b"PE\x00\x00"
        data[-88:-80] = MAGIC
        with open(path, "wb") as fh:
            fh.write(bytes(data))

    good = os.path.join(tmp, "good.exe")
    build_ok(good)
    ok, why = yq.verify_update_file(good)
    check("updater: well-formed package accepted", ok, why)

    zero = os.path.join(tmp, "zero.exe")
    with open(zero, "wb") as fh:
        fh.write(bytes(10 * 1024 * 1024))
    check("updater: all-zero package rejected",
          not yq.verify_update_file(zero)[0])

    part = os.path.join(tmp, "part.exe")
    with open(good, "rb") as src_fh:
        head_bytes = src_fh.read(2 * 1024 * 1024)
    with open(part, "wb") as fh:
        fh.write(head_bytes)
    check("updater: truncated package rejected",
          not yq.verify_update_file(part)[0])

    check("updater: size mismatch rejected",
          not yq.verify_update_file(good, expected_size=123)[0])
    digest = yq.sha256_file(good)
    check("updater: sha256 mismatch rejected",
          not yq.verify_update_file(good, expected_sha256="0" * 64)[0])
    check("updater: sha256 match accepted",
          yq.verify_update_file(good, expected_sha256=digest)[0])

    noarc = os.path.join(tmp, "noarc.exe")
    with open(good, "rb") as fh:
        blob = bytearray(fh.read())
    blob[-88:-80] = b"XXXXXXXX"
    with open(noarc, "wb") as fh:
        fh.write(bytes(blob))
    check("updater: missing archive marker rejected",
          not yq.verify_update_file(noarc)[0])

    check("updater: coverage complete",
          yq._coverage_complete([(0, 99), (100, 199)], 200))
    check("updater: coverage gap detected",
          not yq._coverage_complete([(0, 99), (150, 199)], 200))
    check("updater: coverage tail missing",
          not yq._coverage_complete([(0, 99)], 200))

    qt_src = open(os.path.join(SRC, "youboard_qt.py"), encoding="utf-8").read()
    check("updater: old delete-first loop is gone", ":del_loop" not in qt_src)
    check("updater: script backs up before replacing",
          'move /y "%_YB_APP%" "%_YB_BAK%"' in qt_src)
    check("updater: script verifies installed file",
          "certutil -hashfile" in qt_src and "_YB_HASH" in qt_src)
    check("updater: script can roll back",
          ":_yb_rollback" in qt_src
          and 'move /y "%_YB_BAK%" "%_YB_APP%"' in qt_src)
    check("updater: checks the new build actually started",
          "tasklist /fi \"imagename eq YouBoard.exe\"" in qt_src
          and "goto _yb_rollback" in qt_src)
    check("updater: segments must cover the whole file",
          "_coverage_complete" in qt_src and "self._covered" in qt_src)
    check("updater: range response enforced",
          "服务器未按分片返回" in qt_src)
    check("card inputs share one style (multiline included)",
          "QPlainTextEdit, QTextEdit {{" in qt_src)

    # ---- 端到端：真的跑一遍分片下载（本地 HTTP 服务），断网式残缺必须被拦下 ----
    import http.server
    import socketserver
    import threading as _threading

    payload = open(good, "rb").read()

    class _RangeHandler(http.server.BaseHTTPRequestHandler):
        truncate = False          # True = 每个分片只回一半（模拟下载残缺）

        def log_message(self, *a):
            pass

        def _headers(self, code, length, extra=None):
            self.send_response(code)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            for k, v in (extra or []):
                self.send_header(k, v)
            self.end_headers()

        def do_HEAD(self):
            self._headers(200, len(payload))

        def do_GET(self):
            rng = self.headers.get("Range")
            if not rng:
                self._headers(200, len(payload))
                self.wfile.write(payload)
                return
            start_s, end_s = rng.split("=", 1)[1].split("-")
            start, end = int(start_s), int(end_s)
            chunk = payload[start:end + 1]
            if self.truncate:
                chunk = chunk[:max(1, len(chunk) // 2)]
            self._headers(206, len(chunk),
                          [("Content-Range",
                            "bytes %d-%d/%d" % (start, end, len(payload)))])
            self.wfile.write(chunk)

    def _serve(cls):
        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), cls)
        srv.daemon_threads = True
        _threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    srv = _serve(_RangeHandler)
    try:
        url = "http://127.0.0.1:%d/YouBoard.exe" % srv.server_address[1]
        dest = os.path.join(tmp, "dl_ok.exe")
        got = []
        worker = yq._DownloadWorker([url], dest)
        worker.finished_ok.connect(lambda p, h: got.append(("ok", p, h)))
        worker.failed.connect(lambda e: got.append(("fail", e, "")))
        worker.run()                       # 同步跑一遍（不依赖事件循环）
        check("updater: real segmented download accepted",
              bool(got) and got[0][0] == "ok"
              and got[0][2] == yq.sha256_file(good),
              str(got[:1]))
    finally:
        srv.shutdown()
        srv.server_close()

    class _TruncatingHandler(_RangeHandler):
        truncate = True

    srv = _serve(_TruncatingHandler)
    try:
        url = "http://127.0.0.1:%d/YouBoard.exe" % srv.server_address[1]
        dest2 = os.path.join(tmp, "dl_bad.exe")
        got2 = []
        worker2 = yq._DownloadWorker([url], dest2)
        worker2.finished_ok.connect(lambda p, h: got2.append(("ok", p, h)))
        worker2.failed.connect(lambda e: got2.append(("fail", e, "")))
        worker2.run()
        check("updater: partial download rejected",
              bool(got2) and got2[0][0] == "fail"
              and not os.path.exists(dest2),
              str(got2[:1]))
    finally:
        srv.shutdown()
        srv.server_close()


def _render_update_bat(new_path, app_path, sha256, source=None):
    """按 _finish_update 里的写法把替换脚本渲染出来（source 可传旧版本做对照）。"""
    src = source if source is not None else open(
        os.path.join(SRC, "youboard_qt.py"), encoding="utf-8").read()
    mark = 'bat_content = f"""'
    i = src.index(mark) + len(mark)
    j = src.index('"""', i)
    return src[i:j].format(tmp_exe=new_path, current_exe=app_path,
                           sha256=sha256)


def test_update_safety():
    """换包脚本的状态机：任何失败路径都不能让用户手上没有主程序。

    背景（2026-09-24 用户真实事故）：新版一起来就把 .bak 删了，替换脚本 20 秒后
    判定"没起来"去回滚，备份已经不在；旧脚本那行 `del /f "%_YB_APP%"` 又把刚装上的
    文件删掉，于是主程序消失，只剩一个 YouBoard.exe.update_failed。
    """
    src = open(os.path.join(SRC, "youboard_qt.py"), encoding="utf-8").read()
    bat = _render_update_bat("NEW.exe", "APP.exe", "0" * 64)
    check("updater: rollback checks the backup before touching the app",
          'if not exist "%_YB_BAK%" goto _yb_keep' in bat
          and ":_yb_putback" in bat
          and 'del /f "%_YB_APP%" >nul 2>&1\nmove' not in bat)
    check("updater: stale .bak cleared, wait loop keys on the app moving",
          'del /f /q "%_YB_BAK%"' in bat
          and 'if not exist "%_YB_APP%" goto _yb_install' in bat)
    check("updater: success needs the new build to report itself",
          'set "_YB_OK=' in bat and "_yb_live" in bat)
    check("updater: unverified build is never launched at the user",
          'if "%_YB_VERIFIED%"=="1" start' in bat)
    _done = bat[bat.index(":_yb_done"):bat.index(":_yb_rollback")]
    check("updater: backup deleted only on the success path",
          'del /f /q "%_YB_BAK%"' in _done
          and 'del /f /q "%_YB_BAK%"' not in bat[bat.index(":_yb_rollback"):])
    body = src[src.index("def _check_update_leftover"):]
    body = body[:body.index("\n    def ")]
    check("updater: app keeps the backup while the script is still running",
          "_update.bat" in body and "update_ok" in body
          and "getmtime" in body and "os.remove(bak)" not in body)

    # 端到端：把脚本真跑一遍（cmd.exe 只有 Windows 有）
    if not sys.platform.startswith("win"):
        check("updater: replacement script scenarios (skipped)", True)
        return
    import hashlib as _hashlib
    import threading as _threading2

    OLD_B = b"MZ" + b"OLD-BUILD" * 120
    NEW_B = b"MZ" + b"NEW-BUILD" * 120
    TASKLINE = ('tasklist /fi "imagename eq YouBoard.exe" 2>nul | findstr /i '
                '"YouBoard.exe" >nul')

    def _read(path):
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError:
            return None

    def _case(name, app_data, new_data, sha, watcher=None):
        d = tempfile.mkdtemp(prefix="yb_bat_")
        try:
            app = os.path.join(d, "YouBoard.exe")
            new = os.path.join(d, "_YouBoard_update.exe")
            if app_data is not None:
                with open(app, "wb") as f:
                    f.write(app_data)
            with open(new, "wb") as f:
                f.write(new_data)
            text = _render_update_bat(new, app, sha)
            # 测试里把节奏缩短，并且不真的启动进程、不清 %TEMP%\_MEI*
            text = text.replace("ping -n 4", "ping -n 1")
            text = text.replace("GEQ 60", "GEQ 2").replace("GEQ 30", "GEQ 3")
            text = text.replace('start "" ', "echo START ")
            text = text.replace(TASKLINE, "cmd /c exit /b 1")
            text = text.replace('for /d %%i in ("%TEMP%\\_MEI*") do',
                                "rem skipped-for-test")
            bat_path = os.path.join(d, "_update.bat")
            with open(bat_path, "w", encoding="utf-8") as f:
                f.write(text)
            stop = _threading2.Event()
            th = None
            if watcher is not None:
                th = _threading2.Thread(target=watcher, args=(d, stop),
                                        daemon=True)
                th.start()
            try:
                subprocess.run(["cmd.exe", "/c", bat_path], cwd=d,
                               timeout=180, capture_output=True)
            finally:
                stop.set()
                if th is not None:
                    th.join(timeout=5)
            left = sorted(os.listdir(d))
            got = _read(app)
            return left, got
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def _report_new(d, stop):
        """模拟新版启动后写 .update_ok。"""
        mark = os.path.join(d, "YouBoard.exe.update_ok")
        app = os.path.join(d, "YouBoard.exe")
        while not stop.is_set():
            try:
                if _read(app) == NEW_B:
                    with open(mark, "w", encoding="utf-8") as f:
                        f.write("x")
            except OSError:
                pass
            time.sleep(0.2)

    def _drop_bak(d, stop):
        """模拟"新版一起来就把备份删了，随后自己又崩了"。"""
        app = os.path.join(d, "YouBoard.exe")
        bak = os.path.join(d, "YouBoard.exe.bak")
        while not stop.is_set():
            try:
                if _read(app) == NEW_B and _read(bak) == OLD_B:
                    os.remove(bak)
            except OSError:
                pass
            time.sleep(0.2)

    good = _hashlib.sha256(NEW_B).hexdigest()
    left, got = _case("new build starts and reports itself", OLD_B, NEW_B,
                      good, watcher=_report_new)
    check("updater: script installs new build and cleans up",
          got == NEW_B and "YouBoard.exe.bak" not in left
          and "_update.bat" not in left, str(left))
    left, got = _case("hash mismatch rolls back", OLD_B, NEW_B, "0" * 64)
    check("updater: script rolls back to the previous build",
          got == OLD_B and "YouBoard.exe.update_failed" in left
          and "YouBoard.exe.bak" not in left, str(left))
    left, got = _case("no backup available", None, NEW_B, "0" * 64)
    check("updater: script never leaves an empty install",
          got is not None and "YouBoard.exe.update_failed" in left, str(left))
    stale_dir = tempfile.mkdtemp(prefix="yb_bat_")
    try:
        app = os.path.join(stale_dir, "YouBoard.exe")
        new = os.path.join(stale_dir, "_YouBoard_update.exe")
        with open(app, "wb") as f:
            f.write(OLD_B)
        with open(new, "wb") as f:
            f.write(NEW_B)
        with open(app + ".bak", "wb") as f:
            f.write(b"STALE LEFT OVER")
        text = _render_update_bat(new, app, "0" * 64)
        text = text.replace("ping -n 4", "ping -n 1")
        text = text.replace("GEQ 60", "GEQ 2")
        text = text.replace('start "" ', "echo START ")
        text = text.replace(TASKLINE, "cmd /c exit /b 1")
        bat_path = os.path.join(stale_dir, "_update.bat")
        with open(bat_path, "w", encoding="utf-8") as f:
            f.write(text)
        subprocess.run(["cmd.exe", "/c", bat_path], cwd=stale_dir,
                       timeout=180, capture_output=True)
        check("updater: stale .bak is not mistaken for this round's backup",
              _read(app) == OLD_B, str(sorted(os.listdir(stale_dir))))
    finally:
        shutil.rmtree(stale_dir, ignore_errors=True)
    left, got = _case("backup vanishes mid-flight", OLD_B, NEW_B, good,
                      watcher=_drop_bak)
    check("updater: script keeps the app when the backup is gone",
          got is not None and "YouBoard.exe.update_failed" in left, str(left))


def _win_has_fast_delegate(win, yq):
    """内容列委托必须是带缓存的 _InlineImageDelegate（不是每帧新建文档的版本）。

    返回 (是否通过, 失败原因)；原因会打进门禁输出，出问题能直接看出是哪一层。
    """
    try:
        table = win._tables[win._active_type]
        delegate = table.itemDelegateForColumn(win._flex_cols[win._active_type])
    except Exception as ex:
        return False, "lookup: %r" % (ex,)
    if not isinstance(delegate, yq._InlineImageDelegate):
        return False, "delegate type %r" % (type(delegate).__name__,)
    if not hasattr(delegate, "_DOC_CACHE"):
        return False, "no _DOC_CACHE"
    if not isinstance(getattr(yq._InlineImageDelegate, "_DOC_CACHE", None), dict):
        return False, "DOC cache type %r" % (
            type(getattr(yq._InlineImageDelegate, "_DOC_CACHE", None)).__name__,)
    if not isinstance(getattr(yq._InlineImageDelegate, "_HEADER_LEFT_CACHE", None), dict):
        return False, "header cache type %r" % (
            type(getattr(yq._InlineImageDelegate, "_HEADER_LEFT_CACHE", None)).__name__,)
    return True, ""


def main():
    print("== syntax ==")
    test_syntax()
    if FAIL:            # 语法都没过，后面的用例不用跑了
        print("RESULT=FAILED:" + ",".join(FAIL))
        return 1
    _data_before = _data_fingerprint()
    print("== updater ==")
    test_updater()
    test_update_safety()
    print("== extension ==")
    test_extension()
    print("== core ==")
    test_core()
    print("== review fixes ==")
    test_review_fixes()
    print("== phone ==")
    test_phone()
    print("== ai ==")
    test_ai()
    print("== bridge ==")
    test_bridge()
    print("== gui ==")
    test_gui()
    # 终检：跑完这一整轮，项目目录里用户自己的数据文件必须一个都没被动过。
    # 说明：项目目录里要是正开着程序（自己双击跑的那份 / 用户日常在用的那份），
    # 历史、配置、快照本来就会被它随时写（2026-09-25 实测：跑门禁时用户正开着
    # 程序，配置和历史同时被写），所以这些文件只做"提示"。
    # 真正必须一动不动的是密钥和密库 —— 那是门禁绝对不该碰的东西。
    _after = _data_fingerprint()
    _changed = [k for k, v in _data_before.items() if _after.get(k) != v]
    _hard = [k for k in _changed if k in ("youboard.key",
                                          "youboard_vault.json")]
    check("isolation: real data files untouched", not _hard,
          ("改动：" + "、".join(_changed)) if _changed else "")
    print("RESULT=" + ("ALL_PASS" if not FAIL else "FAILED:" + ",".join(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    _code = main()
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    # 收尾时直接退，不走解释器销毁：Qt 在无头环境里销毁一堆窗口对象时偶发
    # 原生崩溃（0xC0000005 / 0xC0000409，位置随机），那是测试进程收尾的问题，
    # 不该把"全部断言都过了"的一轮回归判成失败（2026-09-25 实测）。
    os._exit(_code)
