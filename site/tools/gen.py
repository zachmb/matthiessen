#!/usr/bin/env python3
"""Builds the new matthtc.com pages and adds the shared head/footer to every page.
Idempotent: blocks between <!--mtc:...--> markers are replaced on each run."""
import re, pathlib, html

SITE = pathlib.Path(__file__).resolve().parents[1]
URL = 'https://matthtc.com'
DESC = 'A quant trading firm at UIUC, Northwestern, Stanford and other schools that trades real money.'

STYLE = """body { background: #fff; color: #000; font-family: "Times New Roman", Times, serif; margin: 20px; }
h1 { font-size: 36px; }
a:link { color: #0000ee; } a:visited { color: #551a8b; }
img { border: 2px solid #000; }
td { padding: 4px; }
pre { font-size: 14px; }
.small { font-size: 12px; }
@media (max-width: 760px) {
  body { margin: 10px; }
  h1 { font-size: 26px; }
  table[width], table[width] > tbody, table[width] > tbody > tr, table[width] > tbody > tr > td { display: block; width: auto; max-width: 100%; box-sizing: border-box; }
  td { padding: 6px; }
  pre { font-size: 12px; white-space: pre-wrap; overflow-wrap: anywhere; }
  tt, code { overflow-wrap: anywhere; }
  table table { display: block; overflow-x: auto; max-width: 100%; }
  ul { padding-left: 20px; }
  li { padding: 4px 0; }
}"""

KATEX = '0.16.11'
EXTRA_CSS = '''
<style>
.navbar { font-size: 16px; margin: 0 0 6px; }
.footer { font-size: 12px; max-width: 680px; margin: 0 auto; }
.footer p { margin: 6px 0; }
.eq { overflow-x: auto; overflow-y: hidden; margin: 8px 0; }
.katex { font-size: 1.08em; }
.katex-display { margin: 6px 0; }
@media (max-width: 760px) {
  .small, .footer { font-size: 14px; }
  .navbar { line-height: 1.2; margin: 4px 0 10px; }
  .navbar a, .footer a { display: inline-block; padding: 7px 3px; }
  .footer p { margin: 2px 0; }
  .eq { margin: 4px 0; }
}
</style>'''

def head_extra(title, path, math):
    t = html.escape(title, quote=True)
    canon = URL + ('/' if path == 'index.html' else '/' + path)
    s = f'''<!--mtc:head-->
<meta name="description" content="{html.escape(DESC, quote=True)}">
<link rel="icon" href="/favicon.ico" sizes="32x32">
<link rel="icon" type="image/png" href="/favicon.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="canonical" href="{canon}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Matthiessen Trading Company">
<meta property="og:title" content="{t}">
<meta property="og:description" content="{html.escape(DESC, quote=True)}">
<meta property="og:url" content="{canon}">
<meta property="og:image" content="{URL}/img/og.jpg">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta name="twitter:card" content="summary_large_image">
<meta name="theme-color" content="#ffffff">''' + EXTRA_CSS
    if math:
        s += f'''
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@{KATEX}/dist/katex.min.css">
<script defer src="https://cdn.jsdelivr.net/npm/katex@{KATEX}/dist/katex.min.js"></script>
<script defer src="https://cdn.jsdelivr.net/npm/katex@{KATEX}/dist/contrib/auto-render.min.js"></script>
<script>
function mtcFit(root) {{ (root || document).querySelectorAll('.katex-display > .katex').forEach(function (k) {{ k.style.fontSize = ''; var r = k.parentNode.clientWidth / k.scrollWidth; if (r < 1) {{ var px = parseFloat(getComputedStyle(k).fontSize); k.style.fontSize = (px * Math.max(0.6, r * 0.97)).toFixed(2) + 'px'; }} }}); }}
function mtcMath(el) {{ if (window.renderMathInElement) {{ renderMathInElement(el, {{ delimiters: [{{left: '$$', right: '$$', display: true}}, {{left: '\\\\(', right: '\\\\)', display: false}}], throwOnError: false }}); mtcFit(el); requestAnimationFrame(function () {{ if (document.fonts) document.fonts.ready.then(function () {{ mtcFit(el); }}); }}); setTimeout(function () {{ mtcFit(el); }}, 800); }} }}
window.addEventListener('resize', function () {{ clearTimeout(window._mf); window._mf = setTimeout(function () {{ mtcFit(); }}, 150); }});
document.addEventListener('DOMContentLoaded', function () {{ mtcMath(document.body); if (document.fonts) document.fonts.ready.then(function () {{ mtcFit(); }}); }});
</script>'''
    return s + '\n<!--/mtc:head-->'

NAV = [('index.html', 'Home'), ('about.html', 'Who We Are'), ('research.html', 'Research'),
       ('puzzles.html', 'Puzzles'), ('careers.html', 'Join Us'), ('contact.html', 'Contact')]

def navbar():
    return '<!--mtc:nav-->\n<p class="navbar">[ ' + ' | '.join(f'<a href="{h}">{n}</a>' for h, n in NAV) + ' ]</p>\n<!--/mtc:nav-->'

FOOTER = '''<!--mtc:footer-->
<div class="footer">
<p>[ ''' + ' | '.join(f'<a href="{h}">{n}</a>' for h, n in NAV) + ''' ]</p>
<p><a href="disclosures.html">Disclosures</a> | <a href="privacy.html">Privacy</a> | <a href="disclosures.html#fraud">Fraud and Impersonation Warning</a> | <a href="credits.html">Photo credits</a></p>
<p>Contact: <a href="mailto:zmb3@illinois.edu">zmb3@illinois.edu</a></p>
<p>&copy; 2026 Matthiessen Trading Company. All rights reserved.</p>
<p>This site is provided for informational and educational purposes only. Nothing on it is investment advice, or an offer or solicitation to buy or sell any security or other financial instrument. Matthiessen Trading Company does not accept money from the public.</p>
</div>
<!--/mtc:footer-->'''

def page(title, body, path):
    return f'''<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} - Matthiessen Trading Company</title>
<style>
{STYLE}
</style>
{head_extra(title + ' - Matthiessen Trading Company', path, '\\(' in body)}
</head>
<body>
<center>
<h1>{title}</h1>
{navbar()}
<hr width="80%" size="3" noshade>
<br>
<table width="680" border="1" cellpadding="10" cellspacing="0" bgcolor="#ffffff"><tr><td align="left">
{body.strip()}
</td></tr></table>
<br>
<hr width="80%" size="3" noshade>
{FOOTER}
</center>
</body>
</html>
'''

PAGES = {}

PAGES['about.html'] = ('Who We Are', '''
<p>Matthiessen Trading Company is a quant trading firm at UIUC, Northwestern, Stanford and other schools. We trade real money.</p>

<p>We write the models, the code and the risk checks ourselves. An idea has to work on data it hasn't seen before it trades, and every live strategy gets a hard limit on how much it can lose, set before the first trade.</p>

<p>Everything runs on our own hardware: a cluster of Macs and PCs with almost 600GB of usable VRAM running local AI models. Our data and models never leave it. The math behind that setup is on the <a href="compute.html">Compute</a> page, and the rest of our notes are on <a href="research.html">Research</a>.</p>

<p><b>What we care about</b></p>
<ul>
<li>Be honest about what you know and what you don't.</li>
<li>Know how a trade loses money before you put it on.</li>
<li>A backtest isn't a result. Count everything you tried, not just what worked.</li>
<li>When something breaks, fix the process, not the person.</li>
<li>Follow the rules of every market we trade in.</li>
</ul>

<p><b>Founders</b></p>
<p><a href="https://andrew.id">andrew.id</a> and <a href="https://zachbas.com">zachbas.com</a></p>

<p>If you want to work with us, read <a href="careers.html">Join Us</a>.</p>

<p class="small">The photos and map on this site are of Matthiessen State Park in LaSalle County, Illinois.</p>
''')

PAGES['puzzles.html'] = ('Puzzles', '''
<p>Here's a puzzle. Send your answer and how you got it to <a href="mailto:zmb3@illinois.edu?subject=Puzzle%20No.%201">zmb3@illinois.edu</a>.</p>

<p><b>Puzzle No. 1 &mdash; December 2026: The Re-roll Game</b></p>
<p>You roll one fair six-sided die and are paid the number showing, in dollars. After seeing the roll you may pay nothing to re-roll, but each re-roll throws away the old result: you are paid whatever the final roll shows. You are allowed at most \\(n\\) re-rolls.</p>
<ol>
<li>What is the fair price of the game when \\(n = 1\\)?</li>
<li>What is the fair price when \\(n = 2\\)?</li>
<li>What is the smallest \\(n\\) for which the game is worth more than $5?</li>
<li>Bonus: how does the answer change if each re-roll costs 25 cents?</li>
</ol>
<p class="small">Hint: work backward from the last roll. With \\(k\\) re-rolls left, keep the current roll only if it beats the value of the game with \\(k-1\\) re-rolls left.</p>

<p><b>Rules</b></p>
<ul>
<li>Give exact answers (fractions are fine) and show how you got them.</li>
<li>Answers are not published on this page.</li>
<li>If you want to <a href="careers.html">join us</a>, say so in the email and attach your resume.</li>
</ul>
<p>More problems, with worked answers, are on the <a href="probability.html">Probability</a> page.</p>
''')

PAGES['careers.html'] = ('Join Us', '''
<p>We take new people every semester, mostly CS, math, ECE and stats students at UIUC, Northwestern, Stanford and other schools. You don't need to know finance.</p>

<p>Here's how it works. You send us code you've written or an answer to the <a href="puzzles.html">puzzle</a>. If it's good, you get access to the cluster and build a strategy. You paper trade it first. If it holds up and we agree on the risks, it goes live with our money and you get a share of what it makes. You never put in your own money.</p>

<p>We care more about what you've built than your resume. If you'd rather ship code than sit in meetings, you'll fit in.</p>

<p>Email <a href="mailto:zmb3@illinois.edu?subject=Matthiessen">zmb3@illinois.edu</a> with your resume, a link to something you built, and your puzzle answer if you did it.</p>

<p class="small">The profit split and who owns the code get written down and signed before anything trades live. If you've signed with another trading firm, check their rules on outside trading first. We're an equal opportunity employer, and we'll never ask you for money or bank details. See the <a href="disclosures.html#fraud">fraud warning</a>.</p>
''')

PAGES['contact.html'] = ('Contact', '''
<table border="1" cellpadding="6" cellspacing="0" style="width:100%">
<tr bgcolor="#c0c0c0"><th align="left" width="30%">Email</th><td><a href="mailto:zmb3@illinois.edu">zmb3@illinois.edu</a></td></tr>
<tr bgcolor="#c0c0c0"><th align="left">Website</th><td><a href="https://matthtc.com">matthtc.com</a></td></tr>
</table>
<p>Our only email address is <b>zmb3@illinois.edu</b>. If you get a message that claims to be from us and asks for money or personal details, read our <a href="disclosures.html#fraud">fraud warning</a> and forward it to <a href="mailto:zmb3@illinois.edu">zmb3@illinois.edu</a>.</p>
''')

PAGES['disclosures.html'] = ('Disclosures', '''
<p><b>Informational purposes only</b></p>
<p>Everything on matthtc.com is provided for informational and educational purposes only. The mathematical notes are general reference material. Nothing on this site is investment, legal, tax or accounting advice, and nothing on it is an offer or solicitation to buy or sell any security, derivative or other financial instrument.</p>

<p><b>No public investment</b></p>
<p>Matthiessen Trading Company trades its own capital. It does not manage money for others, does not offer any fund or product to the public, and does not accept money from the public. It is not registered as a broker-dealer or investment adviser.</p>

<p><b>Past results</b></p>
<p>Any trading results mentioned on this site are past results of the firm&rsquo;s own account. They are not a promise or prediction of future results.</p>

<p><b>Independence</b></p>
<p>Matthiessen Trading Company is an independent company. It is not affiliated with, sponsored by or endorsed by the University of Illinois, Northwestern University, Stanford University or any other university or student organization.</p>

<p><b>No warranty</b></p>
<p>The material on this site may contain errors and may be out of date. It is provided &ldquo;as is,&rdquo; without warranty of any kind. Do not rely on it to make financial decisions.</p>

<p><a name="fraud"></a><b>Fraud and impersonation warning</b></p>
<p>People sometimes pose as trading firms to steal money or personal information. Matthiessen Trading Company will never:</p>
<ul>
<li>ask you to invest, deposit money or buy cryptocurrency;</li>
<li>offer guaranteed returns, trading signals or &ldquo;account management&rdquo;;</li>
<li>contact you through WhatsApp, Telegram or social-media direct messages to offer an investment;</li>
<li>ask job candidates to pay for anything, or for bank details before a written offer.</li>
</ul>
<p>Our only website is <b>matthtc.com</b> and our only email address is <b>zmb3@illinois.edu</b>. Report suspected impersonation to <a href="mailto:zmb3@illinois.edu">zmb3@illinois.edu</a>. In the United States you can also report fraud to the FTC at <a href="https://reportfraud.ftc.gov">reportfraud.ftc.gov</a> and to the FBI at <a href="https://www.ic3.gov">ic3.gov</a>.</p>

<p><b>Third-party content</b></p>
<p>Photographs are from Wikimedia Commons under the licenses listed on the <a href="credits.html">credits</a> page. Map data is &copy; OpenStreetMap contributors.</p>
''')

PAGES['privacy.html'] = ('Privacy', '''
<p>This website does not use cookies, analytics, advertising trackers or any login, and it has no forms.</p>
<p><b>What other services may see</b></p>
<ul>
<li><b>Hosting.</b> The site is served by Vercel, which keeps standard server logs (such as IP address and browser type) to run and secure the service.</li>
<li><b>Map tiles.</b> The map on the home page loads images from OpenStreetMap, which receives your IP address when it does.</li>
<li><b>Libraries.</b> The map and math rendering libraries load from the unpkg and jsDelivr content networks.</li>
</ul>
<p><b>Email</b></p>
<p>If you email us, we use your message and address only to reply and to consider any application you send. We do not sell or share it. To ask us to delete your emails, write to <a href="mailto:zmb3@illinois.edu">zmb3@illinois.edu</a>.</p>
<p class="small">Last updated December 10, 2026.</p>
''')

exec(pathlib.Path(__file__).with_name('research_page.py').read_text())
PAGES['research.html'] = ('Research', research_body())

def write_404():
    return f'''<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>404 Not Found - Matthiessen Trading Company</title>
<style>
{STYLE}
</style>
{head_extra('404 Not Found - Matthiessen Trading Company', '404.html', False)}
</head>
<body>
<center>
<h1>404 Not Found</h1>
<hr width="80%" size="3" noshade>
<p>The page you requested was not found on this server.</p>
<p><img src="/img/p8.jpg" width="240" alt="Lake Falls, Matthiessen State Park"></p>
<p>Try the <a href="/">home page</a> or the <a href="/research.html">Research</a> page.</p>
<hr width="80%" size="3" noshade>
<p class="small"><i>Matthiessen Trading Company &mdash; matthtc.com</i></p>
</center>
</body>
</html>
'''

def sub_block(text, name, new, anchor_re, where):
    """Replace marker block if present, else insert relative to anchor regex."""
    pat = re.compile(rf'<!--mtc:{name}-->.*?<!--/mtc:{name}-->', re.S)
    if pat.search(text):
        return pat.sub(lambda m: new, text, count=1)
    m = re.search(anchor_re, text)
    assert m, (name, anchor_re)
    i = m.start() if where == 'before' else m.end()
    return text[:i] + new + '\n' + text[i:]

def main():
    for path, (title, body) in PAGES.items():
        (SITE / path).write_text(page(title, body, path))
    (SITE / '404.html').write_text(write_404())

    topics = ['fluid-dynamics', 'portfolio', 'volatility', 'stochastic-calculus', 'market-making', 'microstructure',
              'execution', 'stat-arb', 'statistics', 'options', 'probability', 'compute']
    for t in topics:
        p = SITE / f'{t}.html'
        s = p.read_text()
        title = re.search(r'<title>(.*?)</title>', s).group(1)
        s = sub_block(s, 'head', head_extra(title, p.name, True), r'</head>', 'before')
        s = sub_block(s, 'nav', navbar(), r'</h1>\n', 'after')
        # replace the old bare "Home" link line with the shared footer
        s = s.replace('<p><a href="index.html">Home</a></p>\n', '')
        s = sub_block(s, 'footer', FOOTER, r'</center>', 'before')
        p.write_text(s)

    # credits page: head + footer
    p = SITE / 'credits.html'
    s = p.read_text()
    s = sub_block(s, 'head', head_extra('Photo credits - Matthiessen Trading Company', 'credits.html', False), r'</head>', 'before')
    s = s.replace('<p><a href="index.html">Back</a></p>\n', '')
    s = sub_block(s, 'footer', FOOTER, r'</body>', 'before')
    p.write_text(s)

    # home page: head (with KaTeX for the in-map panels), nav, footer
    p = SITE / 'index.html'
    s = p.read_text()
    s = sub_block(s, 'head', head_extra('Matthiessen Trading Company', 'index.html', True), r'</head>', 'before')
    s = sub_block(s, 'nav', '<!--mtc:nav-->\n' + pathlib.Path(__file__).with_name('pitch.html').read_text()
                  + navbar().replace('<!--mtc:nav-->\n', '').replace('\n<!--/mtc:nav-->', '') + '\n<!--/mtc:nav-->',
                  r'<center>\n<br>\n', 'after')
    s = re.sub(r'<hr width="80%" size="3" noshade>\n<p>Founders:.*?</p>\n<p class="small"><a href="credits.html">Photo credits</a></p>\n',
               '<hr width="80%" size="3" noshade>\n<p>Founders: <a href="https://andrew.id">andrew.id</a> &amp; <a href="https://zachbas.com">zachbas.com</a></p>\n', s, flags=re.S)
    s = sub_block(s, 'footer', FOOTER, r'</center>\n<script', 'before')
    p.write_text(s)

if __name__ == '__main__':
    main()
