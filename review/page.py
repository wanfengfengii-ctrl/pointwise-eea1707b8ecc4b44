import sqlite3
from html import escape
from urllib.parse import urlencode

from edition.revisions import Revision
from review.session import ReviewSession, SessionSelection
from review.switch import get_switch
from takes.catalog import get_take


STYLE = '''
:root { color-scheme: light; font-family: system-ui, sans-serif; color: #25332e; background: #f4f3ed; }
body { max-width: 64rem; margin: 0 auto; padding: 2rem 1.25rem; }
a { color: #245b4b; }
header { margin-bottom: 1.5rem; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 20rem), 1fr)); gap: 1rem; }
article { background: #fff; border: 1px solid #cfd6ce; border-radius: .75rem; padding: 1rem 1.25rem; }
article h2 { margin: 0; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: .5rem 1rem; }
dd { margin: 0; overflow-wrap: anywhere; }
audio { width: 100%; }
form { margin-top: 1.5rem; }
button { font: inherit; color: white; background: #245b4b; border: 0; border-radius: .4rem; padding: .65rem 1rem; }
menu { list-style: none; padding: 0; }
menu li { margin: .35rem 0; }
'''


def _document(title: str, body: str) -> str:
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title><style>{STYLE}</style></head>
<body>{body}</body></html>'''


def render_index(items: tuple[str, ...]) -> str:
    links = []
    for item in items:
        url = '/review?' + urlencode({'item': item})
        switch_url = '/review?' + urlencode({'item': item, 'mode': 'switch'})
        links.append(
            f'<li><a href="{escape(url)}">{escape(item)}</a> '
            f'<a href="{escape(switch_url)}">另开可接替单</a></li>'
        )
    if links:
        listing = '<ul>' + ''.join(links) + '</ul>'
    else:
        listing = '<p>请先在剪辑工作区发布甲乙两稿。</p>'
    return _document('桥西社区口述史对听室', '<h1>桥西社区口述史对听室</h1>' + listing)


def _render_lane(db: sqlite3.Connection, review: ReviewSession, selection: SessionSelection) -> str:
    take = get_take(db, selection.take_id)
    if take is None:
        raise RuntimeError('对听单的来源记录丢失')
    lane = selection.lane
    mark = selection.revision.mark
    name = {'A': '甲稿', 'B': '乙稿'}[lane]
    seconds = take.measure.display_seconds()
    player = ''
    if not review.closed:
        player = f'<audio controls preload="none" aria-label="{name} {mark}" src="/media/{review.id}/{lane}"></audio>'
    return f'''<article data-lane="{lane}" data-revision="{mark}" data-revision-id="{selection.revision.id}" data-take="{take.id}">
<h2>{name} · {mark}</h2>
<dl><dt>来源</dt><dd>{escape(take.source)}</dd>
<dt>时长</dt><dd><time>{seconds} 秒</time></dd></dl>
{player}</article>'''


def _readable_b_revisions(db: sqlite3.Connection, review: ReviewSession) -> list[Revision]:
    """Other B revisions of this item whose recording can still be read."""
    rows = db.execute(
        '''SELECT r.* FROM revisions AS r
           JOIN takes AS t ON t.id = r.take_id
           JOIN assets AS a ON a.take_id = r.take_id
           WHERE r.item = ? AND r.lane = 'B' AND r.id != ?
           ORDER BY r.number''',
        (review.item, review.selection('B').revision.id),
    ).fetchall()
    return [Revision.from_row(row) for row in rows]


def _render_switch(db: sqlite3.Connection, review: ReviewSession) -> str:
    switch = get_switch(db, review.id)
    if switch is not None:
        return f'''<section id="verdict" data-original="{escape(switch.original.mark)}" data-effective="{escape(switch.candidate.mark)}">
<h2>接替结果</h2><p>原乙 {escape(switch.original.mark)} · 有效乙 {escape(switch.candidate.mark)}</p>
<p>{escape(switch.verdict)}</p></section>'''
    if review.closed:
        return ''
    effective = review.selection('B').revision
    choices = _readable_b_revisions(db, review)
    if not choices:
        return ''
    entries = ''.join(
        f'<li><label><input type="radio" name="candidate_b" value="{revision.id}" required> '
        f'{escape(revision.mark)} · {escape(get_take(db, revision.take_id).source)}</label></li>'
        for revision in choices
    )
    return f'''<form method="post" action="/review/switch" id="switch-form" data-seen="{effective.id}">
<h2>乙栏接替</h2>
<p>当前有效乙 {escape(effective.mark)}。选择同条目另一份仍可读的乙修订：</p>
<input type="hidden" name="review" value="{review.id}">
<input type="hidden" name="seen_b" value="{effective.id}">
<menu>{entries}</menu>
<button type="submit">接替乙栏</button></form>'''


def render_review(db: sqlite3.Connection, review: ReviewSession, notice: str | None = None) -> str:
    state = 'closed' if review.closed else 'open'
    status = '已结束' if review.closed else '进行中'
    title = f'{review.item} · 对听单 {review.id}'
    lanes = ''.join(_render_lane(db, review, selection) for selection in review.selections)
    effective_b = review.selection('B').revision
    switch = _render_switch(db, review) if review.is_switch else ''
    banner = ''
    if notice:
        banner = (f'<section id="notice" role="alert" data-effective="{escape(effective_b.mark)}">'
                  f'<p>{escape(notice)}</p><p>有效乙仍为 {escape(effective_b.mark)}</p></section>')
    form = ''
    if not review.closed:
        form = f'''<form method="post" action="/review/close">
<input type="hidden" name="review" value="{review.id}">
<button type="submit">结束对听</button></form>'''
    return _document(title, f'''<main data-review="{review.id}" data-state="{state}" data-mode="{review.mode}">
<header><a href="/">返回条目</a><h1>{escape(title)}</h1><p>{status}</p></header>
{banner}<div class="grid">{lanes}</div>{switch}{form}</main>''')


def render_review_unavailable(message: str) -> str:
    return _document('无法对听', f'<h1>无法对听</h1><p>{escape(message)}</p><a href="/">返回条目</a>')
