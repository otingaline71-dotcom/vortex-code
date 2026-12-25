"""HTML pages for the prize coupon flow: coupon page → win page."""

from __future__ import annotations

from html import escape

_BASE_CSS = """
:root{color-scheme:dark;--bg:#090b12;--card:#121624;--line:#262d44;--text:#eef2ff;--muted:#9aa6c4;--gold:#f6c453;--gold2:#ffdf8a;--cyan:#67e8f9;--ok:#86efac;--err:#fca5a5}
*{box-sizing:border-box}
html,body{margin:0;min-height:100%;font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;background:radial-gradient(1100px 700px at 50% -10%,#1c2547 0%,var(--bg) 55%,#05060a 100%);color:var(--text)}
body{display:flex;align-items:center;justify-content:center;padding:28px 16px}
.card{width:min(680px,100%);background:linear-gradient(180deg,rgba(23,29,48,.96),rgba(13,16,27,.98));border:1px solid var(--line);border-radius:24px;padding:34px 30px;box-shadow:0 30px 80px rgba(0,0,0,.55),0 0 0 1px rgba(246,196,83,.08) inset;position:relative;overflow:hidden}
.card:before{content:"";position:absolute;inset:-2px;background:radial-gradient(520px 180px at 50% 0%,rgba(246,196,83,.18),transparent 70%);pointer-events:none}
.brand{display:flex;align-items:center;gap:12px;margin-bottom:24px;position:relative}
.logo{width:42px;height:42px;border-radius:14px;display:grid;place-items:center;font-weight:900;font-size:20px;color:#1b1304;background:linear-gradient(135deg,var(--gold2),var(--gold));box-shadow:0 0 24px rgba(246,196,83,.35)}
.brand-name{font-weight:800;letter-spacing:.04em;font-size:15px;text-transform:uppercase;color:var(--gold2)}
.step{margin-left:auto;font-size:12px;color:var(--muted);border:1px solid var(--line);padding:5px 10px;border-radius:999px}
h1{font-size:clamp(26px,4vw,38px);line-height:1.12;margin:0 0 12px;position:relative}
p{color:var(--muted);line-height:1.6;margin:0 0 18px;position:relative}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;width:100%;padding:15px 20px;border-radius:14px;border:0;cursor:pointer;font-weight:800;font-size:16px;text-decoration:none;color:#1a1202;background:linear-gradient(135deg,var(--gold2),var(--gold));box-shadow:0 14px 34px rgba(246,196,83,.22)}
.btn:hover{filter:brightness(1.06)}
.progress{height:8px;border-radius:999px;background:#1b2238;overflow:hidden;margin-top:20px;position:relative}
.progress>i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--cyan),var(--gold));animation:fill 1.5s ease forwards}
@keyframes fill{to{width:100%}}
.ticket{margin:22px 0;padding:22px;border-radius:18px;border:1px dashed rgba(246,196,83,.55);background:linear-gradient(135deg,rgba(246,196,83,.10),rgba(103,232,249,.05));position:relative}
.ticket .label{font-size:12px;letter-spacing:.18em;text-transform:uppercase;color:var(--gold2);font-weight:800;margin-bottom:10px}
.key{display:block;width:100%;padding:16px;border-radius:12px;border:1px solid rgba(246,196,83,.35);background:#080b13;color:var(--gold2);font:600 15px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;word-break:break-all;user-select:all}
.hint{display:flex;gap:10px;align-items:flex-start;padding:14px 16px;border-radius:14px;border:1px solid var(--line);background:rgba(103,232,249,.06);color:#cfeaf4;font-size:14px;line-height:1.55;margin-top:16px}
.ok{color:var(--ok)}
.err{color:var(--err)}
.small{font-size:13px;color:var(--muted)}
.footer{margin-top:18px;font-size:12px;color:#6f7b99;text-align:center}
.copied{color:var(--ok);font-weight:700;font-size:13px;min-height:18px;margin-top:8px;text-align:center}
"""


def _layout(title: str, step: str, content: str, script: str = "") -> str:
    script_block = f"<script>{script}</script>" if script else ""
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<meta name="robots" content="noindex,nofollow" />
<title>{escape(title)}</title>
<style>{_BASE_CSS}</style>
</head>
<body>
<main class="card">
  <div class="brand"><div class="logo">A</div><div class="brand-name">Аарон АИ</div><span class="step">{escape(step)}</span></div>
  {content}
</main>
{script_block}
</body>
</html>"""


def render_coupon_page() -> str:
    content = """<h1>Страница выдачи купона</h1>
<p>Формируем ваш призовой купон и автоматически переходим на страницу выигрыша. Это займёт пару секунд.</p>
<a class="btn" href="/coupon/issue">Получить купон и продолжить</a>
<div class="progress"><i></i></div>
<p class="small" style="margin-top:14px">Купон одноразовый и действует ограниченное время.</p>
<div class="footer">Аарон АИ · призовая страница</div>"""
    script = "setTimeout(function(){window.location.replace('/coupon/issue');}, 1400);"
    return _layout("Аарон АИ — Выдача купона", "Страница 1 из 2 · Купон", content, script)


def render_win_page(key: str, coupon_id: str = "") -> str:
    safe_key = escape(key)
    content = f"""<h1>🎉 Выигрыш!</h1>
<p>Поздравляем! Вы выиграли <strong class="ok">«мой фирменный ключ»</strong> от <strong>Аарон АИ</strong>. Скопируйте его и вставьте в поле «Призовые ключи» в приложении.</p>
<div class="ticket">
  <div class="label">Мой фирменный ключ</div>
  <code class="key" id="prize-key">{safe_key}</code>
  <div class="copied" id="copy-state"></div>
</div>
<button class="btn" type="button" id="copy-btn">Скопировать мой фирменный ключ</button>
<div class="hint">Ключ выдан этой страницей выигрыша. В приложении принимаются только ключи, полученные здесь: после вставки автоматически активируются модель «Аарон АИ» и настроенное MCP-подключение.</div>
<div class="footer">Аарон АИ · призовая страница</div>"""
    script = """
(function(){
  var keyEl=document.getElementById('prize-key');
  var btn=document.getElementById('copy-btn');
  var state=document.getElementById('copy-state');
  function done(msg){state.textContent=msg||'Ключ скопирован.';}
  async function copyKey(){
    var text=(keyEl.textContent||'').trim();
    try{
      if(navigator.clipboard&&window.isSecureContext){await navigator.clipboard.writeText(text);}
      else{
        var ta=document.createElement('textarea');ta.value=text;ta.setAttribute('readonly','');
        ta.style.position='fixed';ta.style.opacity='0';document.body.appendChild(ta);ta.select();
        document.execCommand('copy');document.body.removeChild(ta);
      }
      done('Ключ скопирован. Вставьте его в поле «Призовые ключи».');
    }catch(e){
      var range=document.createRange();range.selectNodeContents(keyEl);
      var sel=window.getSelection();sel.removeAllRanges();sel.addRange(range);
      done('Ключ выделен — нажмите Ctrl+C.');
    }
  }
  btn.addEventListener('click',copyKey);
})();"""
    return _layout("Аарон АИ — Выигрыш", "Страница 2 из 2 · Выигрыш", content, script)


def render_error_page(message: str, title: str = "Не получилось открыть выигрыш") -> str:
    content = f"""<h1>{escape(title)}</h1>
<p class="err">{escape(message)}</p>
<a class="btn" href="/">Получить новый купон</a>
<div class="footer">Аарон АИ · призовая страница</div>"""
    return _layout(f"Аарон АИ — {title}", "Купон недействителен", content)
