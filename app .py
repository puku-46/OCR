"""OCR受付アプリ（骨組み）。

撮影（または写真を選ぶ）→ 読み取り → 送り先を選ぶ → 受付箱へ送る、までを担当します。
金額・日付・店名などの解析は、各アプリ（家計簿・医療費）側で行います。

送り先は3つ:
    家計簿 / 医療費 … 受付箱（スプレッドシート）に1行追記します
    テキストのみ    … 画面に表示するだけ（保存しません）。コピーして使います

Streamlit の Secrets に必要なもの:
    APP_PASSWORD     = "アプリのパスワード"
    INBOX_SHEET_ID   = "受付箱を置くスプレッドシートのID"
    [gcp_service_account]   ← サービスアカウントのJSONの中身をそのまま
"""
import hmac
import json

import streamlit as st
import streamlit.components.v1 as components

from inbox import add_to_inbox
from ocr_core import (
    mask_sensitive,
    normalize_text,
    prepare_image,
    read_text,
    to_jpeg,
    vision_text_and_lines,
)

st.set_page_config(page_title="OCR受付", page_icon="📷", layout="centered")


# ==========================================
# パスワード認証
# ==========================================
def require_login():
    if st.session_state.get("authed"):
        return
    st.title("📷 OCR受付")
    pw = st.text_input("パスワード", type="password")
    if st.button("ログイン"):
        if hmac.compare_digest(pw, st.secrets["APP_PASSWORD"]):
            st.session_state["authed"] = True
            st.rerun()
        else:
            st.error("パスワードが違います")
    st.stop()


# ==========================================
# 読み取り（Vision主役、だめならTesseract）
# ==========================================
def get_creds():
    """サービスアカウントの認証情報（辞書）を Secrets から取り出す。無ければ None。
    次の2つの書き方に対応しています。
      1) [gcp_service_account] の下に、JSONの中身を1項目ずつ書いたもの
      2) [gspread] の下に、json_secrets = '''{ ...JSONそのまま... }''' と書いたもの"""
    s = st.secrets
    if "gcp_service_account" in s:
        return dict(s["gcp_service_account"])
    if "gspread" in s and "json_secrets" in s["gspread"]:
        return json.loads(s["gspread"]["json_secrets"], strict=False)
    return None


def run_ocr(img_bytes):
    """（行を組み直した文字, 読み取り順の文字, エンジン名）を返す"""
    creds_info = get_creds()
    reason = "Vision未設定:Secretsに認証情報（gcp_service_account または gspread）がありません"

    if creds_info:
        try:
            jpg = to_jpeg(prepare_image(img_bytes, False))      # Visionには元の写真を送る
            raw, lines = vision_text_and_lines(jpg, creds_info)
            return normalize_text(lines or raw), normalize_text(raw), "Google Vision"
        except Exception as e:
            reason = f"Visionが使えませんでした:{type(e).__name__}:{str(e)[:80]}"
            pass                                                # 失敗したら予備のTesseractへ

    text, engine = read_text(img_bytes, creds_info=None)
    return text, text, engine.replace("Vision未設定", reason)


# ==========================================
# 画面
# ==========================================
def set_capture(enabled):
    """ファイル選択ボタンに capture="environment" を付け外しする。
    付けると、スマホでタップしたとき、背面（外向き）カメラが直接開く。
    ※ Streamlit の内部の作りに頼った方法です。効かなくなった場合も、
      「写真を選ぶ」から「写真を撮る」で撮影できます。"""
    flag = "true" if enabled else "false"
    components.html(
        f"""
        <script>
        const enable = {flag};
        const doc = window.parent.document;
        function apply() {{
            doc.querySelectorAll('input[type="file"]').forEach(function (el) {{
                if (enable) {{ el.setAttribute('capture', 'environment'); }}
                else {{ el.removeAttribute('capture'); }}
            }});
        }}
        apply();
        new MutationObserver(apply).observe(doc.body, {{childList: true, subtree: true}});
        </script>
        """,
        height=0,
    )


require_login()

st.title("📷 OCR受付")

dest = st.radio("送り先", ["家計簿", "医療費", "テキストのみ"], horizontal=True)
MODE_BACK = "スマホで撮影（背面カメラ）"
MODE_PICK = "写真を選ぶ"
MODE_PC = "パソコンのカメラ"
mode = st.radio("入力方法", [MODE_BACK, MODE_PICK, MODE_PC], horizontal=True)

if mode == MODE_PC:
    photo = st.camera_input("書類を撮影")
else:
    set_capture(mode == MODE_BACK)           # 撮影モードのときだけ、背面カメラを直接開く
    label = "ここをタップして撮影" if mode == MODE_BACK else "写真を選ぶ"
    photo = st.file_uploader(label, type=["jpg", "jpeg", "png"], key=f"up_{mode}")

if photo is not None and st.button("読み取る", type="primary"):
    with st.spinner("読み取り中…"):
        text, raw, engine = run_ocr(photo.getvalue())
    st.session_state["ocr"] = {"text": text, "raw": raw, "engine": engine}

res = st.session_state.get("ocr")
if res:
    st.caption(f"読み取りエンジン：{res['engine']}")
    if res["engine"].startswith("Tesseract") or res["engine"].startswith("読み取り失敗"):
        st.warning("Google Vision が使えなかったため、予備の読み取りです。精度が下がる場合があります。")

    edited = st.text_area("読み取り結果（必要なら直せます）", res["text"], height=320)

    if dest == "テキストのみ":
        st.caption("右上のアイコンでコピーできます。この内容は保存されません。")
        st.code(edited, language=None)
    else:
        mask = st.checkbox(
            "長い番号（会員番号・カード番号など）を伏せ字にして送る",
            value=(dest == "医療費"),
        )
        memo = st.text_input("メモ（任意）")
        if st.button(f"「{dest}」の受付箱へ送る", type="primary"):
            body = mask_sensitive(edited) if mask else edited
            raw_body = mask_sensitive(res["raw"]) if mask else res["raw"]
            try:
                item_id = add_to_inbox(
                    get_creds(),
                    st.secrets["INBOX_SHEET_ID"],
                    dest, body, raw_body, res["engine"], memo,
                )
                st.success(f"受付箱に送りました（ID：{item_id}）")
                st.session_state.pop("ocr", None)
            except Exception as e:
                st.error(f"送信に失敗しました：{type(e).__name__}：{str(e)[:100]}")
