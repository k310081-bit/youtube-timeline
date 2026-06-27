import streamlit as st
import feedparser
from datetime import datetime
from streamlit_gsheets import GSheetsConnection
from gspread.exceptions import WorksheetNotFound
import html
import requests
import re
import pandas as pd

st.set_page_config(page_title="Noise-less YouTube", layout="wide")

VIDEOS_WS = "videos"
STATUS_WATCH_LATER = "watch_later"
STATUS_WATCHED = "watched"
VIDEO_STATE_COLUMNS = ["video_id", "status", "title", "link", "author", "updated_at"]

COMPACT_UI_CSS = """
<style>
.block-container {
    padding-top: 0.75rem;
    padding-bottom: 0.5rem;
    padding-left: max(0.5rem, env(safe-area-inset-left));
    padding-right: max(0.5rem, env(safe-area-inset-right));
    max-width: 100%;
}
h1 {
    font-size: 1.2rem !important;
    font-weight: 700 !important;
    margin-bottom: 0.35rem !important;
    padding-bottom: 0 !important;
}
[data-testid="stTabs"] [data-baseweb="tab-list"] {
    gap: 0.25rem;
}
[data-testid="stTabs"] [data-baseweb="tab"] {
    padding: 0.35rem 0.5rem;
    font-size: 0.82rem;
}
[data-testid="stCaptionContainer"] p {
    font-size: 0.75rem;
    margin-bottom: 0.25rem;
}
[data-testid="stVerticalBlock"] > div {
    gap: 0.2rem;
}
[data-testid="stMarkdownContainer"] p,
[data-testid="stMarkdownContainer"] div {
    margin-bottom: 0;
}
.video-card {
    margin: 0;
    padding: 6px 0;
    border-bottom: 1px solid rgba(0, 0, 0, 0.08);
}
.video-row {
    display: flex;
    align-items: flex-start;
    gap: 8px;
    text-decoration: none;
    color: inherit;
}
.video-row:hover .video-title {
    color: #065fd4;
}
.video-thumb-wrap {
    flex: 0 0 112px;
    width: 112px;
}
.video-thumb {
    display: block;
    width: 100%;
    aspect-ratio: 16 / 9;
    object-fit: cover;
    border-radius: 6px;
    background: #ececec;
}
.video-meta {
    flex: 1;
    min-width: 0;
    padding-top: 1px;
}
.video-title {
    margin: 0 0 3px 0;
    font-size: 0.84rem;
    font-weight: 600;
    line-height: 1.25;
    color: #0f0f0f;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
}
.video-sub {
    margin: 0;
    font-size: 0.72rem;
    line-height: 1.2;
    color: #606060;
}
div[data-testid="column"] .stButton > button {
    min-height: 1.55rem;
    padding: 0.1rem 0.35rem;
    font-size: 0.68rem;
    line-height: 1.1;
    border-radius: 999px;
}
@media (max-width: 480px) {
    .video-thumb-wrap {
        flex-basis: 104px;
        width: 104px;
    }
    .video-title {
        font-size: 0.8rem;
    }
    .video-sub {
        font-size: 0.68rem;
    }
}
</style>
"""


def inject_compact_ui_styles() -> None:
    st.markdown(COMPACT_UI_CSS, unsafe_allow_html=True)


inject_compact_ui_styles()
st.title("📺 自分だけの静かなタイムライン")

VIDEOS_WS = "videos"
STATUS_WATCH_LATER = "watch_later"
STATUS_WATCHED = "watched"
VIDEO_STATE_COLUMNS = ["video_id", "status", "title", "link", "author", "updated_at"]


def channel_rss_url(channel_id: str, exclude_shorts: bool) -> str:
    """チャンネルのRSS URLを返す。exclude_shorts 時は長尺動画のみ（UULF プレイリスト）。"""
    if exclude_shorts:
        playlist_id = f"UULF{channel_id[2:]}"
        return f"https://www.youtube.com/feeds/videos.xml?playlist_id={playlist_id}"
    return f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"


def extract_video_id(link: str) -> str | None:
    match = re.search(r"(?:v=|/shorts/|youtu\.be/)([\w-]{11})", link)
    return match.group(1) if match else None


def ensure_videos_worksheet(conn) -> None:
    """videos シートが無ければヘッダー付きで自動作成する。"""
    try:
        conn.read(worksheet=VIDEOS_WS, ttl=0)
    except WorksheetNotFound:
        empty = pd.DataFrame(columns=VIDEO_STATE_COLUMNS)
        conn.create(worksheet=VIDEOS_WS, data=empty)


def load_video_states(conn) -> pd.DataFrame:
    ensure_videos_worksheet(conn)
    try:
        df = conn.read(worksheet=VIDEOS_WS, ttl=0)
        if df.empty or "video_id" not in df.columns:
            return pd.DataFrame(columns=VIDEO_STATE_COLUMNS)
        return df
    except WorksheetNotFound:
        return pd.DataFrame(columns=VIDEO_STATE_COLUMNS)


def set_video_status(conn, states_df: pd.DataFrame, video: dict, status: str) -> None:
    video_id = video.get("video_id") or extract_video_id(video["link"])
    if not video_id:
        return

    row = {
        "video_id": video_id,
        "status": status,
        "title": video["title"],
        "link": video["link"],
        "author": video["author"],
        "updated_at": datetime.now().strftime("%Y/%m/%d %H:%M"),
    }
    states_df = states_df[states_df["video_id"] != video_id]
    states_df = pd.concat([states_df, pd.DataFrame([row])], ignore_index=True)
    ensure_videos_worksheet(conn)
    conn.update(data=states_df, worksheet=VIDEOS_WS)


def remove_video_status(conn, states_df: pd.DataFrame, video_id: str) -> None:
    states_df = states_df[states_df["video_id"] != video_id].reset_index(drop=True)
    ensure_videos_worksheet(conn)
    conn.update(data=states_df, worksheet=VIDEOS_WS)


def format_published(published) -> str:
    if not published:
        return ""
    return datetime(*published[:6]).strftime("%Y/%m/%d %H:%M")


def render_video_card_html(video: dict) -> None:
    title = html.escape(video["title"])
    author = html.escape(video["author"])
    link = html.escape(video["link"], quote=True)
    thumb_url = video.get("thumbnail") or f"https://i.ytimg.com/vi/{video['video_id']}/hqdefault.jpg"
    thumb_url = html.escape(thumb_url, quote=True)

    pub_time = format_published(video.get("published"))
    subtitle = f"{author} · {pub_time}" if pub_time else author

    st.markdown(
        f"""
        <div class="video-card">
            <a class="video-row" href="{link}" target="_blank" rel="noopener noreferrer">
                <div class="video-thumb-wrap">
                    <img class="video-thumb" src="{thumb_url}" alt="" loading="lazy">
                </div>
                <div class="video-meta">
                    <p class="video-title">{title}</p>
                    <p class="video-sub">{subtitle}</p>
                </div>
            </a>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_video_card(
    video: dict,
    *,
    prefix: str,
    show_watch_later_btn: bool = True,
    show_watched_btn: bool = True,
    show_remove_btn: bool = False,
) -> None:
    render_video_card_html(video)

    actions = []
    if show_watch_later_btn:
        actions.append(("wl", "あとで見る", STATUS_WATCH_LATER))
    if show_watched_btn:
        actions.append(("wd", "視聴済み", STATUS_WATCHED))
    if show_remove_btn:
        actions.append(("rm", "解除", None))

    if not actions:
        return

    _, btn_area = st.columns([1.05, 2.45], gap="small")
    with btn_area:
        btn_cols = st.columns(len(actions), gap="small")
        vid = video["video_id"]

        for col, (action_key, label, status) in zip(btn_cols, actions):
            with col:
                if st.button(label, key=f"{prefix}_{action_key}_{vid}"):
                    if status is None:
                        remove_video_status(conn, video_states, vid)
                    else:
                        set_video_status(conn, video_states, video, status)
                    st.rerun()


# Googleスプレッドシートへのコネクションを確立
conn = st.connection("gsheets", type=GSheetsConnection)

# 1. データの読み込み（キャッシュをクリアして常に最新を取得）
try:
    df = conn.read(ttl=0)
    if df.empty or "id" not in df.columns:
        df = pd.DataFrame(columns=["name", "id"])
except Exception:
    df = pd.DataFrame(columns=["name", "id"])

video_states = load_video_states(conn)
watched_ids = set(video_states.loc[video_states["status"] == STATUS_WATCHED, "video_id"])
watch_later_ids = set(video_states.loc[video_states["status"] == STATUS_WATCH_LATER, "video_id"])

# サイドバー：フィルター・チャンネル登録
with st.sidebar:
    st.header("表示フィルター")
    exclude_shorts = st.checkbox(
        "ショート動画（Shorts）を除外",
        value=True,
        help="長尺の教養番組などをじっくり見たい時に、Shorts がタイムラインに混ざるのを防ぎます。",
    )
    hide_watched = st.checkbox(
        "視聴済みを非表示",
        value=True,
        help="見終わった動画をタイムラインから隠して、画面をスッキリ保ちます。",
    )

    st.markdown("---")
    st.header("チャンネル管理")
    new_url = st.text_input("YouTubeチャンネルのURLを入力")

    if st.button("登録"):
        if new_url:
            try:
                res = requests.get(new_url)
                match = re.search(r'(?:"channelId":"|/channel/)(UC[\w-]{22})', res.text)

                if match:
                    channel_id = match.group(1)

                    if channel_id not in df["id"].values:
                        new_row = pd.DataFrame([{"name": "新規追加チャンネル", "id": channel_id}])
                        df = pd.concat([df, new_row], ignore_index=True)
                        conn.update(data=df)
                        st.success("スプレッドシートにチャンネルを追加しました！")
                        st.rerun()
                    else:
                        st.warning("そのチャンネルは既に登録されています。")
                else:
                    st.error("チャンネルIDが見つかりませんでした。")
            except Exception:
                st.error("URLの読み込みに失敗しました。")
        else:
            st.warning("URLを入力してください。")

    st.markdown("---")
    st.subheader("登録済みチャンネル")
    for i, row in df.iterrows():
        col1, col2 = st.columns([3, 1])
        col1.write(f"・ {row['name']}")
        if col2.button("解除", key=f"del_{i}"):
            df = df.drop(i).reset_index(drop=True)
            conn.update(data=df)
            st.rerun()

# 2. タイムラインの取得と結合
all_videos = []

for i, row in df.iterrows():
    rss_url = channel_rss_url(row["id"], exclude_shorts)
    feed = feedparser.parse(rss_url)

    if row["name"] == "新規追加チャンネル" and feed.feed.get("title"):
        df.at[i, "name"] = feed.feed.title
        conn.update(data=df)
        st.rerun()

    for entry in feed.entries:
        video_id = extract_video_id(entry.link)
        if not video_id:
            continue

        all_videos.append({
            "video_id": video_id,
            "title": entry.title,
            "link": entry.link,
            "author": entry.author,
            "published": entry.published_parsed,
            "thumbnail": entry.media_thumbnail[0]["url"] if "media_thumbnail" in entry else None,
        })

timeline_videos = [
    v for v in all_videos
    if v["video_id"] not in watch_later_ids
    and (not hide_watched or v["video_id"] not in watched_ids)
]
timeline_videos.sort(key=lambda x: x["published"], reverse=True)

watch_later_rows = video_states[video_states["status"] == STATUS_WATCH_LATER].copy()
if not watch_later_rows.empty:
    watch_later_rows = watch_later_rows.sort_values("updated_at", ascending=False)

# 3. タブ表示
if df.empty and watch_later_rows.empty:
    st.info("サイドバーからチャンネルを登録してください。")
else:
    filter_note = " · Shorts 除外中" if exclude_shorts else ""
    tab_timeline, tab_watch_later = st.tabs([
        f"タイムライン ({len(timeline_videos)})",
        f"あとで見る ({len(watch_later_rows)})",
    ])

    with tab_timeline:
        if not df.empty:
            if timeline_videos:
                st.caption(f"未処理の動画{filter_note}")
                for video in timeline_videos:
                    render_video_card(video, prefix="tl")
            else:
                st.info("表示する動画がありません。すべて視聴済みか、あとで見るに追加済みです。")
        else:
            st.info("サイドバーからチャンネルを登録してください。")

    with tab_watch_later:
        if watch_later_rows.empty:
            st.info("「あとで見る」に追加した動画がここに表示されます。")
        else:
            st.caption("電車内などで見る動画をストックしておけます。")
            for _, row in watch_later_rows.iterrows():
                video = {
                    "video_id": row["video_id"],
                    "title": row["title"],
                    "link": row["link"],
                    "author": row["author"],
                    "thumbnail": f"https://i.ytimg.com/vi/{row['video_id']}/hqdefault.jpg",
                }
                render_video_card(
                    video,
                    prefix="stock",
                    show_watch_later_btn=False,
                    show_remove_btn=True,
                )
