import streamlit as st
import feedparser
from datetime import datetime
from streamlit_gsheets import GSheetsConnection
from gspread.exceptions import WorksheetNotFound
import html
import requests
import re
import pandas as pd
from concurrent.futures import ThreadPoolExecutor
from collections import OrderedDict
from threading import Lock
from time import monotonic, sleep
from random import uniform

RSS_CACHE_SECONDS = 600
RSS_MAX_WORKERS = 4
RSS_FAILURE_CACHE_SECONDS = 60
RSS_CACHE_MAX_ENTRIES = 512
SHEET_CACHE_SECONDS = 60
CHANNEL_COLUMNS = ["name", "id"]

st.set_page_config(page_title="Noise-less YouTube", layout="wide")

VIDEOS_WS = "videos"
STATUS_WATCH_LATER = "watch_later"
STATUS_WATCHED = "watched"
VIDEO_STATE_COLUMNS = ["video_id", "status", "title", "link", "author", "updated_at"]

COMPACT_UI_CSS = """
<style>
.block-container {max-width:780px; padding:4.1rem .75rem 2rem !important;}
[data-testid="stHeader"] {background:var(--background-color, inherit);}
[data-testid="stMainBlockContainer"] > [data-testid="stVerticalBlock"] {gap:.45rem;}
[data-testid="stTabs"] [data-baseweb="tab-list"] {gap:.6rem;}
[data-testid="stTabs"] [data-baseweb="tab"] {font-size:.82rem; padding:.4rem .25rem;}
.app-brand {font-size:1.35rem; font-weight:750; letter-spacing:-.04em; line-height:1.25; margin-bottom:.15rem;}
.video-card {padding:.45rem 0 .1rem; border-top:1px solid color-mix(in srgb,currentColor 13%,transparent);}
.video-row {display:flex; align-items:flex-start; gap:.6rem; color:inherit !important; text-decoration:none !important;}
.video-thumb-wrap {flex:0 0 132px; width:132px;}
.video-thumb {display:block; width:100%; aspect-ratio:16/9; object-fit:cover; border-radius:9px;}
.video-meta {flex:1; min-width:0;}
.video-card .video-title {margin:0 0 .2rem !important; font-size:.85rem !important; font-weight:650; line-height:1.3 !important; color:inherit; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; overflow-wrap:anywhere;}
.video-card .video-sub {margin:0 !important; font-size:.69rem !important; line-height:1.25 !important; opacity:.7; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;}
.stButton > button {border-radius:9px;}
[class*="st-key-video_actions_"] [data-testid="stHorizontalBlock"] {display:flex !important; flex-direction:row !important; flex-wrap:nowrap !important; gap:.4rem !important;}
[class*="st-key-video_actions_"] [data-testid="stColumn"] {flex:1 1 0 !important; width:0 !important; min-width:0 !important;}
[class*="st-key-video_actions_"] .stButton > button {min-height:2rem !important; padding:.15rem .35rem !important; font-size:.73rem !important; border-radius:8px;}
[class*="st-key-video_actions_"] .stButton > button p {font-size:.73rem !important; line-height:1.2 !important;}
@media(max-width:480px) {
.block-container {padding:4rem .65rem 2rem !important;}
.video-thumb-wrap {flex-basis:112px; width:112px;}
.video-card .video-title {font-size:.82rem !important;}
}

/* Follow the active Streamlit theme, including its native dark mode. */
.app-brand, .video-card, .video-card .video-row,
.video-card .video-meta, .video-card .video-title, .video-card .video-sub {
    color: var(--text-color, inherit) !important;
}
.video-card {border-top-color: color-mix(in srgb, var(--text-color, currentColor) 13%, transparent);}
@media (prefers-color-scheme: dark) {
    .app-brand, .video-card, .video-card .video-row,
    .video-card .video-meta, .video-card .video-title, .video-card .video-sub {
        color: var(--text-color, #f1f3f5) !important;
    }
}
</style>
"""


def inject_compact_ui_styles() -> None:
    st.markdown(COMPACT_UI_CSS, unsafe_allow_html=True)


inject_compact_ui_styles()
st.markdown('<div class="app-brand">Noise-less YouTube</div>', unsafe_allow_html=True)

def channel_rss_url(channel_id: str, exclude_shorts: bool) -> str:
    """チャンネルのRSS URLを返す。exclude_shorts 時は長尺動画のみ（UULF プレイリスト）。"""
    if exclude_shorts:
        playlist_id = f"UULF{channel_id[2:]}"
        return f"https://www.youtube.com/feeds/videos.xml?playlist_id={playlist_id}"
    return f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"


def extract_video_id(link: str) -> str | None:
    match = re.search(r"(?:v=|/shorts/|youtu\.be/)([\w-]{11})", link)
    return match.group(1) if match else None


def read_sheet(conn, worksheet: str | None, columns: list[str]) -> pd.DataFrame:
    """シートを一度だけ読み込む。動画シートは初回のみ作成。"""
    try:
        if worksheet is None:
            df = conn.read(ttl=0)
        else:
            df = conn.read(worksheet=worksheet, ttl=0)
    except WorksheetNotFound:
        if worksheet != VIDEOS_WS:
            raise
        df = pd.DataFrame(columns=columns)
        conn.create(worksheet=worksheet, data=df)
    if df.empty:
        return pd.DataFrame(columns=columns)
    if not set(columns).issubset(df.columns):
        raise ValueError("スプレッドシートの必要な列がありません。")
    return df


def load_sheet_snapshot(conn, worksheet: str | None, columns: list[str], *, force=False) -> pd.DataFrame:
    """閲覧時はセッション内で短時間再利用し、操作による再実行を軽くする。"""
    snapshots = st.session_state.setdefault("sheet_snapshots", {})
    key = worksheet or "channels"
    saved = snapshots.get(key)
    if not force and saved and monotonic() - saved[0] < SHEET_CACHE_SECONDS:
        return saved[1].copy(deep=True)
    df = read_sheet(conn, worksheet, columns)
    snapshots[key] = (monotonic(), df.copy(deep=True))
    return df


def save_sheet_snapshot(conn, worksheet: str | None, df: pd.DataFrame) -> None:
    """保存成功後のみキャッシュを更新し、次の再実行で即座に反映する。"""
    snapshots = st.session_state.setdefault("sheet_snapshots", {})
    key = worksheet or "channels"
    try:
        if worksheet is None:
            conn.update(data=df)
        else:
            conn.update(data=df, worksheet=worksheet)
    except Exception:
        snapshots.pop(key, None)
        raise
    snapshots[key] = (monotonic(), df.copy(deep=True))


def set_video_status(conn, video: dict, status: str) -> None:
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
    # 別のセッションでの更新を極力失わないよう、書き込み前には最新を読む。
    states_df = load_sheet_snapshot(conn, VIDEOS_WS, VIDEO_STATE_COLUMNS, force=True)
    states_df = states_df[states_df["video_id"] != video_id]
    states_df = pd.concat([states_df, pd.DataFrame([row])], ignore_index=True)
    save_sheet_snapshot(conn, VIDEOS_WS, states_df)


def remove_video_status(conn, video_id: str) -> None:
    states_df = load_sheet_snapshot(conn, VIDEOS_WS, VIDEO_STATE_COLUMNS, force=True)
    states_df = states_df[states_df["video_id"] != video_id].reset_index(drop=True)
    save_sheet_snapshot(conn, VIDEOS_WS, states_df)


def valid_channel_name(value) -> str:
    """プレイリスト名や未取得のプレースホルダーを正式名称として保存しない。"""
    if not isinstance(value, str):
        return ""
    name = value.strip()
    if name.casefold() in {"", "videos", "uploads", "動画", "アップロード",
                          "新規追加チャンネル", "nan", "none"}:
        return ""
    return name


def fetch_rss(channel_id: str, exclude_shorts: bool) -> dict:
    """一時的な通信障害のみ1回再試行。失敗理由は安全な短い文言で返す。"""
    url = channel_rss_url(channel_id, exclude_shorts)
    error_detail = ""
    for attempt in range(2):
        retryable = False
        delay = 1.0
        try:
            response = requests.get(url, timeout=(3.05, 10))
            response.raise_for_status()
            feed = feedparser.parse(response.content)
            # HTMLのエラーページ等を空の正常なフィードとして扱わない。
            if not feed.get("version") or (feed.get("bozo") and not feed.entries):
                raise ValueError("RSS形式が不正")
            feed_title = feed.feed.get("title", "")
            # UULFのtitleはチャンネル名ではなくVideosなどになり得る。
            candidates = [entry.get("author") for entry in feed.entries] + [
                feed.feed.get("author")
            ]
            if not exclude_shorts:
                candidates.insert(0, feed_title)
            title = next((name for value in candidates
                          if (name := valid_channel_name(value))), "")
            videos = []
            for entry in feed.entries:
                link = entry.get("link") or ""
                video_id = extract_video_id(link)
                if not video_id:
                    continue
                thumbnails = entry.get("media_thumbnail") or []
                videos.append({
                    "video_id": video_id,
                    "title": entry.get("title", ""),
                    "link": link,
                    "author": valid_channel_name(entry.get("author")) or title,
                    "published": entry.get("published_parsed"),
                    "thumbnail": thumbnails[0].get("url") if thumbnails else None,
                })
            # エントリは存在するのに動画を一件も解釈できない場合は前回分を保護。
            if feed.entries and not videos:
                raise ValueError("動画情報を解析できません")
            return {"title": title, "videos": videos, "error": False, "detail": ""}
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            error_detail = f"HTTP {status}" if status is not None else "HTTPエラー"
            retryable = status in (408, 429) or (status is not None and 500 <= status < 600)
            # 長いRetry-Afterは無視して再試行せず、次回の更新に委ねる。
            retry_after = exc.response.headers.get("Retry-After") if exc.response is not None else None
            if retry_after:
                try:
                    delay = max(delay, float(retry_after))
                    if delay > 3:
                        retryable = False
                except ValueError:
                    retryable = False
        except requests.exceptions.Timeout:
            error_detail = "通信タイムアウト"
            retryable = True
        except requests.exceptions.ConnectionError:
            error_detail = "接続エラー"
            retryable = True
        except requests.exceptions.RequestException:
            error_detail = "通信エラー"
        except ValueError:
            error_detail = "RSS解析エラー"
        except Exception:
            error_detail = "動画情報の処理エラー"
        if attempt == 0 and retryable:
            sleep(delay + uniform(0, 0.4))
        else:
            break
    return {"title": "", "videos": [], "error": True, "detail": error_detail}


def fetch_channel_feed(channel_id: str, exclude_shorts: bool, resolve_name: bool) -> dict:
    """必要な場合だけ通常のRSSで名前を補完。動画のShorts設定は変えない。"""
    result = fetch_rss(channel_id, exclude_shorts)
    if exclude_shorts and resolve_name and not result["title"]:
        # 429・5xxなどの一時的な障害中は追加アクセスを避ける。
        detail = result["detail"]
        if not result["error"] or detail == "HTTP 404":
            normal_feed = fetch_rss(channel_id, False)
            if not normal_feed["error"]:
                result["title"] = normal_feed["title"]
    if result["title"]:
        for video in result["videos"]:
            if not video["author"]:
                video["author"] = result["title"]
    return result


@st.cache_resource
def rss_cache_store():
    """公開RSSのみをプロセス内に保持。再起動時には失われる。"""
    return OrderedDict(), Lock()


def fetch_feed_batch(channel_ids: tuple[str, ...], exclude_shorts: bool,
                     *, force: bool = False, name_lookup_ids=()) -> dict:
    """成功は10分、失敗は1分待機。更新に失敗しても最終成功データを残す。"""
    if not channel_ids:
        return {}
    cache, lock = rss_cache_store()
    name_lookup_ids = set(name_lookup_ids)
    # セッションをまたいだ同時更新による重複取得を防ぐ。
    with lock:
        now = monotonic()
        targets = []
        for channel_id in channel_ids:
            key = (channel_id, exclude_shorts)
            saved = cache.get(key)
            if saved is None or force or now - saved["checked_at"] >= (
                RSS_FAILURE_CACHE_SECONDS if saved["error"] else RSS_CACHE_SECONDS
            ):
                targets.append(channel_id)
        if targets:
            with ThreadPoolExecutor(max_workers=min(RSS_MAX_WORKERS, len(targets))) as executor:
                results = executor.map(
                    lambda cid: fetch_channel_feed(cid, exclude_shorts, cid in name_lookup_ids),
                    targets,
                )
                for channel_id, result in zip(targets, results):
                    key = (channel_id, exclude_shorts)
                    old = cache.get(key, {})
                    cache[key] = {
                        "checked_at": monotonic(),
                        "success": old.get("success") if result["error"] else result,
                        "title": result["title"] or old.get("title", ""),
                        "error": result["error"],
                        "detail": result["detail"],
                    }
        feeds = {}
        for channel_id in channel_ids:
            key = (channel_id, exclude_shorts)
            saved = cache[key]
            success = saved["success"]
            feeds[channel_id] = {
                "title": saved["title"],
                "videos": success["videos"] if success is not None else [],
                "error": saved["error"],
                "detail": saved["detail"],
                "using_stale": saved["error"] and success is not None,
            }
            cache.move_to_end(key)
        while len(cache) > RSS_CACHE_MAX_ENTRIES:
            cache.popitem(last=False)
        return feeds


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
    subtitle = author

    st.markdown(
        f"""
        <div class="video-card">
            <a class="video-row" href="{link}" target="_blank" rel="noopener noreferrer">
                <div class="video-thumb-wrap">
                    <img class="video-thumb" src="{thumb_url}" alt="" loading="lazy">
                </div>
                <div class="video-meta">
                    <p class="video-title">{title}</p>
                    <p class="video-sub" title="{html.escape(video['author'], quote=True)}">{subtitle}</p>
                    <p class="video-sub">{pub_time}</p>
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
    actions = []
    if show_watch_later_btn:
        actions.append(("wl", "あとで見る", STATUS_WATCH_LATER))
    if show_watched_btn:
        actions.append(("wd", "視聴済み", STATUS_WATCHED))
    if show_remove_btn:
        actions.append(("rm", "解除", None))

    render_video_card_html(video)
    if not actions:
        return
    with st.container(key=f"video_actions_{prefix}_{video['video_id']}"):
        btn_cols = st.columns(len(actions), gap="small")
        vid = video["video_id"]
        for col, (action_key, label, status) in zip(btn_cols, actions):
            with col:
                if st.button(label, key=f"{prefix}_{action_key}_{vid}", use_container_width=True):
                    try:
                        if status is None:
                            remove_video_status(conn, vid)
                        else:
                            set_video_status(conn, video, status)
                    except Exception:
                        st.error("保存に失敗しました。再度お試しください。")
                    else:
                        st.rerun()


# Googleスプレッドシートへのコネクションを確立
conn = st.connection("gsheets", type=GSheetsConnection)

# 1. データの読み込み（手動更新時はシートも再取得）
manual_refresh = st.button("↻ 更新", key="refresh_timeline")
try:
    df = load_sheet_snapshot(conn, None, CHANNEL_COLUMNS, force=manual_refresh)
    video_states = load_sheet_snapshot(conn, VIDEOS_WS, VIDEO_STATE_COLUMNS, force=manual_refresh)
except Exception:
    st.error("スプレッドシートを読み込めませんでした。「更新」で再試行してください。")
    st.stop()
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
                res = requests.get(new_url, timeout=(3.05, 10))
                res.raise_for_status()
                match = re.search(r'(?:"channelId":"|/channel/)(UC[\w-]{22})', res.text)

                if match:
                    channel_id = match.group(1)

                    latest = load_sheet_snapshot(conn, None, CHANNEL_COLUMNS, force=True)
                    if channel_id not in latest["id"].values:
                        new_row = pd.DataFrame([{"name": "新規追加チャンネル", "id": channel_id}])
                        latest = pd.concat([latest, new_row], ignore_index=True)
                        save_sheet_snapshot(conn, None, latest)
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
            try:
                latest = load_sheet_snapshot(conn, None, CHANNEL_COLUMNS, force=True)
                latest = latest[latest["id"] != row["id"]].reset_index(drop=True)
                save_sheet_snapshot(conn, None, latest)
            except Exception:
                st.error("チャンネルの解除に失敗しました。")
            else:
                st.rerun()

# 2. タイムラインの取得と結合
all_videos = []
channel_ids = tuple(sorted(set(df["id"].dropna().astype(str))))
name_lookup_ids = {
    str(row["id"]) for _, row in df.iterrows()
    if not valid_channel_name(row["name"])
}
with st.spinner("動画を取得中…"):
    feeds = fetch_feed_batch(channel_ids, exclude_shorts,
                             force=manual_refresh, name_lookup_ids=name_lookup_ids)

failed_channels = []
pending_names = {}
for _, row in df.iterrows():
    channel_id = str(row["id"])
    feed = feeds.get(channel_id)
    if feed is None:
        failed_channels.append((str(row["name"]), channel_id, "チャンネルID未取得", False))
        continue
    name = valid_channel_name(row["name"]) or feed["title"] or str(row["name"])
    if feed["error"]:
        failed_channels.append((name, channel_id, feed["detail"], feed["using_stale"]))
    if not valid_channel_name(row["name"]) and valid_channel_name(feed["title"]):
        pending_names[channel_id] = feed["title"]
    # キャッシュ内の辞書を直接変更しない。取得元に投稿者名がなければ既知の名称を表示。
    all_videos.extend(
        {**video, "author": video["author"] or name}
        for video in feed["videos"]
    )

# 新規チャンネルの名称更新は、全件まとめて最大1回の書き込み。
if pending_names:
    try:
        latest = load_sheet_snapshot(conn, None, CHANNEL_COLUMNS, force=True)
        changed = False
        for i, row in latest.iterrows():
            if not valid_channel_name(row["name"]) and str(row["id"]) in pending_names:
                latest.at[i, "name"] = pending_names[str(row["id"])]
                changed = True
        if changed:
            save_sheet_snapshot(conn, None, latest)
    except Exception:
        st.warning("チャンネル名を更新できませんでした。")
    else:
        if changed:
            st.rerun()

if failed_channels:
    stale_count = sum(item[3] for item in failed_channels)
    message = f"{len(failed_channels)}件のチャンネルの更新に失敗しました。"
    if stale_count:
        message += f" うち{stale_count}件は前回取得分を表示しています。"
    st.warning(message + "「更新」で再試行できます。")
    with st.expander("更新エラーの詳細"):
        for name, channel_id, detail, stale in failed_channels:
            suffix = " · 前回分を表示中" if stale else " · 未取得"
            st.caption(f"{name}（{channel_id}）：{detail}{suffix}")

timeline_videos = [
    v for v in all_videos
    if v["video_id"] not in watch_later_ids
    and (not hide_watched or v["video_id"] not in watched_ids)
]
timeline_videos.sort(key=lambda x: x["published"] or (), reverse=True)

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
                if failed_channels:
                    st.info("取得できたチャンネルに表示対象の動画がありません。")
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


