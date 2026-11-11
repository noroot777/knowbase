"""Long posts must be complete before insertion, or stay retryable at the old watermark."""
import json
import time
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from kb import config
from kb.collectors import FetchScope
from kb.feeds import grab_store, registry as reg, sync, translate, x_browser, x_channels, x_post
from kb.feeds.x_cdp import CdpTransportError
from tests.test_x_channels import ChannelBase
from tests.test_x_collectors import FRESH_ISO, tweet

URL = 'https://x.com/Example/status/123'
PREVIEW = 'Review EVERY app. Ask me which ones I still'
BODY = PREVIEW + ' use rather than guessing.\n\n2. Open details.\n\n4. Ask before changing anything.'
OLD = '2026-10-01T00:00:00Z'


def snapshot(text=BODY, **extra):
    return dict(at='123', id='123', text=text, truncated=False, login=False, **extra)


class Page:
    def __init__(self, *snaps):
        self.snaps = list(snaps or [snapshot()])
        self.urls = []
        self.reads = 0

    def open_page(self, url):
        pass

    def goto(self, url):
        self.urls.append(url)
        return {}

    def eval(self, script):
        self.reads += 1
        snap = self.snaps.pop(0) if len(self.snaps) > 1 else self.snaps[0]
        if isinstance(snap, Exception):
            raise snap
        return json.dumps(snap)


def preview(context=''):
    item = tweet('123', text=PREVIEW, context=context)
    item['truncated'] = True
    return x_browser._entry(item)


class PostTests(unittest.TestCase):
    def setUp(self):
        fast = patch.object(x_post, 'STEP', 0.0)
        fast.start()
        self.addCleanup(fast.stop)

    def test_full_post_replaces_both_body_and_preview_title(self):
        entries, note = x_post.fill([preview()], session=Page())
        self.assertEqual('', note)
        self.assertEqual(BODY, entries[0]['body'])
        self.assertEqual(BODY.splitlines()[0], entries[0]['title'])
        self.assertNotIn(x_post.HINT, entries[0])
        self.assertEqual('post', entries[0]['content_kind'])

    def test_repost_context_survives_but_pinned_context_is_not_added(self):
        for context, prefix in [('Someone reposted', '> Someone reposted\n\n'), ('Pinned', '')]:
            with self.subTest(context=context):
                entries, _ = x_post.fill([preview(context)], session=Page())
                self.assertEqual(prefix + BODY, entries[0]['body'])

    def test_short_posts_never_open_detail_pages(self):
        item = x_browser._entry(tweet('124', text='short'))
        page = Page()
        kept, note = x_post.fill([item], session=page)
        self.assertEqual([item], kept)
        self.assertEqual('', note)
        self.assertEqual([], page.urls)

    def test_waits_for_a_stable_full_body_after_the_preview(self):
        folded = dict(snapshot(PREVIEW), truncated=True)
        page = Page(folded, snapshot('partly loaded'), snapshot(), snapshot())
        self.assertEqual(BODY, x_post.fetch(URL, page))
        self.assertEqual(4, page.reads)

    def test_mismatched_page_reply_preview_and_empty_text_cannot_be_stored(self):
        for snap in [dict(snapshot(), at='999'), dict(snapshot(), id='999'),
                     dict(snapshot(), truncated=True), snapshot('')]:
            with self.subTest(snap=snap), patch.object(x_post, 'SECONDS', 0.002):
                kept, note = x_post.fill([preview()], session=Page(snap))
                self.assertEqual([], kept)
                self.assertIn('1 条折叠推文', note)

    def test_session_failures_are_not_hidden_as_retryable_post_counts(self):
        short = x_browser._entry(tweet('124', text='short'))
        for snap in [dict(snapshot(), login=True), CdpTransportError('disconnected')]:
            with self.subTest(snap=snap):
                page = Page(snap)
                with self.assertRaises(x_post.PostSessionUnavailable):
                    x_post.fill([preview(), short, preview()], session=page)
                self.assertEqual([URL], page.urls)

    def test_stop_and_budget_do_not_start_any_navigation(self):
        for kwargs in [{'should_stop': lambda: True}, {'deadline': time.monotonic() - 1}]:
            with self.subTest(kwargs=kwargs):
                page = Page()
                kept, note = x_post.fill([preview()], session=page, **kwargs)
                self.assertEqual([], kept)
                self.assertIn('暂缓补全', note)
                self.assertIn('同步已停止' if 'should_stop' in kwargs else '时间预算用完', note)
                self.assertNotIn('没取到', note)
                self.assertEqual([], page.urls)

    def test_an_expired_session_aborts_remaining_accounts_in_both_channels(self):
        for attach in [False, True]:
            for snap, reason in [(dict(snapshot(), login=True), '重新登录'),
                                 (CdpTransportError('disconnected'), '会话中断'),
                                 (EOFError('closed'), '会话中断')]:
                with self.subTest(attach=attach, reason=reason):
                    page = Page(snap)
                    short = x_browser._entry(tweet('124', text='short'))
                    with patch.object(x_browser, 'browser_session', return_value=nullcontext(page)), \
                         patch.object(x_browser, '_harvest_one', side_effect=[([short], ''),
                                      ([preview(), preview()], ''), ([preview()], '')]) as collect:
                        result = x_browser.harvest([('First', OLD), ('Example', OLD), ('Next', OLD)],
                                                   profile='', attach=attach)
                    self.assertEqual([short], result['First']['entries'])
                    self.assertEqual('', result['First']['error'])
                    self.assertEqual(2, collect.call_count)
                    self.assertEqual([URL], page.urls)
                    for handle in ['Example', 'Next']:
                        self.assertEqual([], result[handle]['entries'])
                        self.assertIn(reason, result[handle]['error'])
                        self.assertNotIn('watermark', result[handle])

    def test_halt_is_latched_without_dropping_unrelated_short_posts(self):
        short = x_browser._entry(tweet('124', text='short'))
        page = Page()
        stop = Mock(return_value=True)
        kept, note = x_post.fill([preview(), short, preview()], session=page,
                                 should_stop=stop)
        self.assertEqual([short], kept)
        self.assertIn('2 条折叠推文暂缓补全', note)
        self.assertIn('同步已停止', note)
        self.assertEqual([], page.urls)
        stop.assert_called_once()

    def test_stopping_after_a_successful_post_keeps_it_and_defers_the_rest(self):
        page = Page()
        kept, note = x_post.fill([preview(), preview(), preview()], session=page,
                                 should_stop=lambda: page.reads >= 2)
        self.assertEqual([BODY], [entry['body'] for entry in kept])
        self.assertEqual([URL], page.urls)
        self.assertIn('2 条折叠推文暂缓补全', note)
        self.assertIn('同步已停止', note)

    def test_one_post_timeout_does_not_consume_the_shared_batch_budget(self):
        other = dict(preview(), url='https://x.com/Example/status/124')
        with patch.object(x_post, 'fetch', side_effect=[x_post.PostUnavailable('单条超时'), BODY]):
            kept, note = x_post.fill([preview(), other], session=Page(),
                                     deadline=time.monotonic() + 10)
        self.assertEqual([x_post.merge(other, BODY)], kept)
        self.assertIn('1 条折叠推文的完整正文没取到', note)
        self.assertNotIn('暂缓', note)

    def test_success_advances_the_watermark_and_keeps_the_full_post(self):
        with patch.object(x_browser, 'browser_session', return_value=nullcontext(Page())), \
             patch.object(x_browser, '_harvest_one', return_value=([preview()], '')):
            result = x_browser.harvest([('Example', OLD)], profile='')['Example']
        self.assertEqual(BODY, result['entries'][0]['body'])
        self.assertEqual('', result['incomplete'])
        self.assertEqual(x_browser._utc(x_browser._as_published(FRESH_ISO)),
                         x_browser._utc(result['watermark']))

    def test_explicit_absence_finishes_without_waiting_for_the_timeout(self):
        page = Page(dict(snapshot(''), id='', ready='complete', empty=True))
        with patch.object(x_post, 'SECONDS', 0.02):
            with self.assertRaisesRegex(x_post.PostUnavailable, '不存在'):
                x_post.fetch(URL, page)
        self.assertEqual(2, page.reads)

    def test_loading_and_stale_absence_cannot_discard_an_existing_post(self):
        gone = dict(snapshot(''), id='', ready='complete', empty=True)
        for first in [dict(gone, at='999'), dict(gone, ready='loading'), gone,
                      dict(snapshot(), empty=True)]:
            with self.subTest(first=first):
                page = Page(first, snapshot(), snapshot())
                self.assertEqual(BODY, x_post.fetch(URL, page))

    def test_deleted_posts_do_not_get_inserted_or_freeze_either_channel_watermark(self):
        for attach in [False, True]:
            page = Page(dict(snapshot(''), id='', ready='complete', empty=True))
            with self.subTest(attach=attach), patch.object(x_post, 'SECONDS', 0.02), \
                 patch.object(x_browser, 'browser_session', return_value=nullcontext(page)), \
                 patch.object(x_browser, '_harvest_one', return_value=([preview()], '')):
                result = x_browser.harvest([('Example', OLD)], profile='', attach=attach)['Example']
            self.assertEqual([], result['entries'])
            self.assertEqual('', result['incomplete'])
            self.assertEqual(1, result['unavailable_count'])
            self.assertEqual(URL, result['unavailable'][0]['url'])
            self.assertIn('不存在', result['unavailable'][0]['reason'])
            self.assertIn('跳过 1 条', result['note'])
            self.assertEqual(x_browser._utc(x_browser._as_published(FRESH_ISO)),
                             x_browser._utc(result['watermark']))
            self.assertEqual(2, page.reads)

    def test_one_deleted_post_does_not_hide_another_posts_retryable_failure(self):
        gone = dict(snapshot(''), id='', ready='complete', empty=True)
        other = dict(preview(), url='https://x.com/Example/status/124')
        failed = dict(snapshot(''), at='124', id='', ready='complete', failed=True)
        page = Page(gone, gone, failed, failed)
        with patch.object(x_post, 'SECONDS', 0.02), \
             patch.object(x_browser, 'browser_session', return_value=nullcontext(page)), \
             patch.object(x_browser, '_harvest_one', return_value=([preview(), other], '')):
            result = x_browser.harvest([('Example', OLD)], profile='')['Example']
        self.assertEqual([], result['entries'])
        self.assertEqual(OLD, result['watermark'])
        self.assertTrue(result['incomplete'])
        self.assertEqual(1, result['unavailable_count'])
        self.assertIn('跳过 1 条', result['note'])

    def test_detail_rate_limit_aborts_remaining_accounts_in_both_channels(self):
        short = x_browser._entry(tweet('124', text='short'))
        for attach in [False, True]:
            page = Page(dict(snapshot(''), id='', ready='complete', limited=True, dom_problem='limited'))
            with self.subTest(attach=attach), patch.object(x_post, 'SECONDS', 0.02), \
                 patch.object(x_browser, 'browser_session', return_value=nullcontext(page)), \
                 patch.object(x_browser, '_harvest_one',
                              side_effect=[([short], ''), ([preview()], ''), ([preview()], '')]) as collect:
                result = x_browser.harvest([('First', OLD), ('Example', OLD), ('Next', OLD)],
                                           profile='', attach=attach)
            self.assertEqual([short], result['First']['entries'])
            self.assertEqual(2, collect.call_count)
            self.assertEqual([URL], page.urls)
            for handle in ['Example', 'Next']:
                self.assertIn('频率', result[handle]['error'])
                self.assertNotIn('watermark', result[handle])

    def test_timeline_rate_limit_uses_the_same_batch_abort(self):
        page = Page(dict(snapshot(''), articles=0, ready='complete', empty=False, limited=True, dom_problem='limited'))
        with patch.object(x_browser, 'browser_session', return_value=nullcontext(page)), \
             patch.object(x_browser, '_harvest_one', side_effect=lambda page, handle, floor:
                          x_browser._wait_state(page, handle, time.monotonic() + 1)) as collect:
            result = x_browser.harvest([('Example', OLD), ('Next', OLD)], profile='')
        self.assertEqual(1, collect.call_count)
        self.assertIn('频率', result['Next']['error'])

    def test_request_error_returns_promptly_without_claiming_absence_or_rate_limiting(self):
        failed = dict(snapshot(''), id='', ready='complete', failed=True, dom_problem='failed')
        page = Page(failed)
        with patch.object(x_post, 'SECONDS', 0.1), \
             patch.object(x_post.time, 'sleep') as sleep:
            with self.assertRaisesRegex(x_post.PostUnavailable, 'X.*请求出错') as failure:
                x_post.fetch(URL, page)
        self.assertNotIsInstance(failure.exception, x_post.PostGone)
        self.assertEqual(2, page.reads)
        self.assertEqual(1, sleep.call_count)

    def test_transient_errors_and_limits_need_consecutive_confirmations(self):
        for signal in ['failed', 'limited']:
            with self.subTest(signal=signal):
                failed = dict(snapshot(''), id='', ready='complete', dom_problem=signal, **{signal: True})
                page = Page(failed, snapshot(BODY), failed, snapshot(BODY), snapshot(BODY))
                self.assertEqual(BODY, x_post.fetch(URL, page))
                self.assertEqual(5, page.reads)

    def test_unscoped_error_cannot_classify_a_previous_or_unsettled_detail_page(self):
        for changes in [dict(at='999', ready='complete'), dict(at='999', ready='loading'),
                        dict(ready='loading')]:
            with self.subTest(changes=changes):
                failed = dict(snapshot(''), id='', ready='complete', failed=True,
                              dom_problem='failed' if changes['ready'] == 'complete' else '')
                failed.update(changes)
                page = Page(failed, failed, snapshot(BODY), snapshot(BODY))
                self.assertEqual(BODY, x_post.fetch(URL, page))

    def test_request_error_keeps_the_account_retryable_and_next_account_can_succeed(self):
        short = x_browser._entry(tweet('124', text='short'))
        for attach in [False, True]:
            page = Page(dict(snapshot(''), id='', ready='complete', failed=True, dom_problem='failed'))
            with self.subTest(attach=attach), \
                 patch.object(x_post, 'SECONDS', 0.1), \
                 patch.object(x_browser, 'browser_session', return_value=nullcontext(page)), \
                 patch.object(x_browser, '_harvest_one',
                              side_effect=[([preview()], ''), ([short], '')]) as collect:
                result = x_browser.harvest([('Example', OLD), ('Next', OLD)],
                                           profile='', attach=attach)
            self.assertEqual(2, collect.call_count)
            self.assertEqual([], result['Example']['entries'])
            self.assertEqual(OLD, result['Example']['watermark'])
            self.assertIn('X 页面请求出错', result['Example']['incomplete'])
            self.assertEqual([short], result['Next']['entries'])

    def test_timeline_request_error_is_account_local_and_confirmed_twice(self):
        page = Page(dict(snapshot(''), articles=0, ready='complete', empty=False,
                         limited=False, failed=True, dom_problem='failed'))
        with patch.object(x_browser.time, 'sleep'), \
             self.assertRaisesRegex(x_browser.XBrowserError, 'X.*请求出错'):
            x_browser._wait_state(page, 'Example', time.monotonic() + 0.1)
        self.assertEqual(2, page.reads)

    def test_timeline_transient_request_error_and_limit_can_recover(self):
        good = dict(snapshot(BODY), articles=1, ready='complete', empty=False, limited=False)
        for signal in ['failed', 'limited']:
            with self.subTest(signal=signal), patch.object(x_browser.time, 'sleep'):
                bad = dict(good, articles=0)
                bad[signal] = True
                bad['dom_problem'] = signal
                page = Page(bad, good)
                self.assertEqual(good, x_browser._wait_state(page, 'Example', time.monotonic() + 0.1))
                self.assertEqual(2, page.reads)


class StoredPostTests(ChannelBase):
    def setUp(self):
        super().setUp()
        from tests.x_harvest_fixture import prefetched
        self.enterContext(prefetched(x_browser.harvest))

    def test_session_errors_reach_failure_details_without_advancing_the_stored_watermark(self):
        source = self.sub()
        for channel in [x_channels.BROWSER, x_channels.ATTACH]:
            for snap, reason in [(dict(snapshot(), login=True), '重新登录'),
                                 (CdpTransportError('disconnected'), '会话中断')]:
                with self.subTest(channel=channel, reason=reason):
                    settings = self.settings(channel)
                    x_channels.save_watermark(source['id'], channel, OLD)
                    source = reg.subscription('social', source['id'])
                    with patch.object(x_browser, 'browser_session', return_value=nullcontext(Page(snap))), \
                         patch.object(x_browser, '_harvest_one', return_value=([preview()], '')):
                        x_channels.prefetch([source], settings)
                    summary = {'errors': [], 'failed_ids': []}
                    try:
                        x_channels.take(source, settings)
                    except ValueError as error:
                        self.assertTrue(sync._save_failure(source, error, summary))
                    else:
                        self.fail('session failure was reported as a successful partial result')
                    saved = reg.subscription('social', source['id'])
                    self.assertIn(reason, saved['last_error'])
                    self.assertIn(reason, summary['errors'][0]['reason'])
                    self.assertEqual(OLD, x_channels.watermark(saved, channel))
                    with reg.db() as conn:
                        self.assertEqual(0, conn.execute('SELECT count(*) FROM feed_items').fetchone()[0])

    def test_quote_only_rows_are_not_stored_and_can_be_captured_after_text_loads(self):
        source = self.sub()
        for index, channel in enumerate([x_channels.BROWSER, x_channels.ATTACH]):
            item = dict(tweet(str(550 + index), text=''), quoted=True)
            settings = self.settings(channel)
            for text, expected in [('', 0), ('Now the author text is loaded', 1)]:
                with self.subTest(channel=channel, text=text):
                    item['text'] = text
                    entries = x_browser._select([item], None, 'Example')
                    with patch.object(x_browser, 'browser_session', return_value=nullcontext(Page())), \
                         patch.object(x_browser, '_harvest_one', return_value=(entries, '')):
                        x_channels.prefetch([source], settings)
                        added = sync._save_result(source, x_channels.take(source, settings), FetchScope())
                    self.assertEqual(expected, added)
                    with reg.db() as conn:
                        row = conn.execute('SELECT body FROM feed_items WHERE url=?',
                                           (item['url'],)).fetchone()
                    self.assertEqual(text if expected else None, row['body'] if row else None)

    def test_only_deleted_posts_commit_the_observed_watermark_without_inserting_a_preview(self):
        source = self.sub()
        for channel in [x_channels.BROWSER, x_channels.ATTACH]:
            settings = self.settings(channel)
            x_channels.save_watermark(source['id'], channel, OLD)
            source = reg.subscription('social', source['id'])
            page = Page(dict(snapshot(''), id='', ready='complete', empty=True))
            with self.subTest(channel=channel), patch.object(x_post, 'STEP', 0.0), \
                 patch.object(x_browser, 'browser_session', return_value=nullcontext(page)), \
                 patch.object(x_browser, '_harvest_one', return_value=([preview()], '')):
                x_channels.prefetch([source], settings)
                added = sync._save_result(source, x_channels.take(source, settings), FetchScope())
            self.assertEqual(0, added)
            saved = reg.subscription('social', source['id'])
            self.assertEqual(x_browser._utc(x_browser._as_published(FRESH_ISO)),
                             x_browser._utc(x_channels.watermark(saved, channel)))
            self.assertEqual('', saved['last_note'])
            self.assertIn('跳过 1 条远端明确不可用推文', saved['last_notice'])
            self.assertIn(URL, saved['last_notice'])
            self.assertIn('不存在', saved['last_notice'])
            with reg.db() as conn:
                self.assertEqual(0, conn.execute('SELECT count(*) FROM feed_items').fetchone()[0])

    def test_refetch_does_not_fix_existing_rows_but_versioned_replacement_does(self):
        source = self.sub()
        reg.put_items(source, [preview()])
        sync.export('social')
        with reg.db() as conn:
            row = dict(conn.execute('SELECT * FROM feed_items').fetchone())
            conn.execute("UPDATE feed_items SET body_zh='残文译文',translated_at='old'")
        complete, _ = x_post.fill([preview()], session=Page())
        reg.put_items(source, complete)
        with reg.db() as conn:
            self.assertEqual(PREVIEW, conn.execute('SELECT body FROM feed_items').fetchone()[0])
        self.assertTrue(grab_store.replace(row, complete[0]))
        with reg.db() as conn:
            updated = dict(conn.execute('SELECT * FROM feed_items').fetchone())
        self.assertEqual(BODY, updated['body'])
        self.assertEqual('', updated['body_zh'])
        self.assertEqual('', updated['translated_at'])
        self.assertEqual('post', updated['content_kind'])
        self.assertEqual(row['exported_hash'], updated['exported_hash'])
        self.assertEqual(1, updated['extract_stale'])
        self.assertEqual(row['content_rev'] + 1, updated['content_rev'])
        self.assertFalse(grab_store.replace(row, dict(complete[0], body='late stale body')))
        self.assertFalse(translate._save(row['key'], '旧标题', '旧译文', (row['title'], row['body'])))
        sync.export('social')
        text = (config.vault_root() / row['path']).read_text()
        self.assertEqual(1, text.count('4. Ask before changing anything.'))
