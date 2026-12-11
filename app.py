#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rifa Posada: entrega de boletos y boleto para rascar. Solo biblioteca estándar + segno (vendor/).
Compatible con Python 3.6. Uso interno."""
import csv
import io
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE, "vendor"))
import segno  # noqa: E402

DB_PATH = os.path.join(BASE, "rifa.db")
PASS_PATH = os.path.join(BASE, "admin.txt")
PORT = int(os.environ.get("RIFA_PORT", "8085"))
DEFAULT_URL = os.environ.get("RIFA_URL", "http://192.168.123.4:%d/" % PORT)
WRITE_LOCK = threading.Lock()
SESSIONS = set()


def db():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS empleados(
            nomina INTEGER PRIMARY KEY, nombre TEXT NOT NULL, departamento TEXT,
            boleto INTEGER UNIQUE, hora_registro TEXT,
            entregado_en TEXT, premio TEXT, rascado_en TEXT);
        CREATE TABLE IF NOT EXISTS premios(id INTEGER PRIMARY KEY AUTOINCREMENT, nombre TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS config(k TEXT PRIMARY KEY, v TEXT);
        """)
        if "pantalla_en" not in [r[1] for r in c.execute("PRAGMA table_info(empleados)")]:
            c.execute("ALTER TABLE empleados ADD COLUMN pantalla_en TEXT")
        for k, v in (("fase", "cerrada"), ("url", DEFAULT_URL), ("sorteo", "0")):
            c.execute("INSERT OR IGNORE INTO config(k,v) VALUES(?,?)", (k, v))


def cfg(c, k):
    r = c.execute("SELECT v FROM config WHERE k=?", (k,)).fetchone()
    return r["v"] if r else None


def set_cfg(c, k, v):
    c.execute("INSERT OR REPLACE INTO config(k,v) VALUES(?,?)", (k, v))


def admin_password():
    if not os.path.exists(PASS_PATH):
        pw = secrets.token_urlsafe(9)
        with open(PASS_PATH, "w") as f:
            f.write(pw)
        os.chmod(PASS_PATH, 0o600)
    with open(PASS_PATH) as f:
        return f.read().strip()


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def now_ms():
    t = time.time()
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) + (".%03d" % int((t % 1) * 1000))


def enmascarar(nombre):
    """Muestra solo las 2 primeras letras de cada palabra: GONZALEZ JARAMILLO -> GO*** JA***"""
    out = []
    for w in (nombre or "").split():
        out.append(w if len(w) <= 2 else w[:2] + "***")
    return " ".join(out)


FALLOS = {}
FALLOS_GLOBAL = []
VENTANA = 600


def login_bloqueado(ip):
    ahora = time.time()
    FALLOS[ip] = [t for t in FALLOS.get(ip, []) if ahora - t < VENTANA]
    FALLOS_GLOBAL[:] = [t for t in FALLOS_GLOBAL if ahora - t < VENTANA]
    return len(FALLOS[ip]) >= 5 or len(FALLOS_GLOBAL) >= 30


def registrar_fallo(ip):
    FALLOS.setdefault(ip, []).append(time.time())
    FALLOS_GLOBAL.append(time.time())


def boleto_txt(n):
    return "%04d" % n


# ───────────────────────── lógica ─────────────────────────
def importar_csv(texto):
    texto = texto.lstrip("﻿")
    rd = csv.DictReader(io.StringIO(texto))
    campos = [(x or "").strip().lower() for x in (rd.fieldnames or [])]
    if "nomina" not in campos or "nombre" not in campos:
        raise ValueError("El CSV debe tener las columnas nomina y nombre")
    rd.fieldnames = campos
    nuevos = actualizados = renumerados = omitidos = 0
    with WRITE_LOCK, db() as c:
        usados = set(r[0] for r in c.execute("SELECT boleto FROM empleados WHERE boleto IS NOT NULL"))
        siguiente = (max(usados) if usados else 0) + 1
        for row in rd:
            try:
                nomina = int((row.get("nomina") or "").strip())
            except ValueError:
                omitidos += 1
                continue
            nombre = (row.get("nombre") or "").strip()
            depto = (row.get("departamento") or "").strip()
            hora = (row.get("hora_registro") or "").strip()
            if not nombre:
                omitidos += 1
                continue
            ex = c.execute("SELECT boleto FROM empleados WHERE nomina=?", (nomina,)).fetchone()
            if ex:
                c.execute("UPDATE empleados SET nombre=?, departamento=?, hora_registro=? WHERE nomina=?",
                          (nombre, depto, hora, nomina))
                actualizados += 1
                continue
            try:
                b = int((row.get("boleto") or "").strip())
            except ValueError:
                b = 0
            if b <= 0 or b in usados:
                if b > 0:
                    renumerados += 1
                b = siguiente
                while b in usados:
                    b += 1
                siguiente = b + 1
            usados.add(b)
            c.execute("INSERT INTO empleados(nomina,nombre,departamento,boleto,hora_registro) VALUES(?,?,?,?,?)",
                      (nomina, nombre, depto, b, hora))
            nuevos += 1
    return {"nuevos": nuevos, "actualizados": actualizados, "renumerados": renumerados, "omitidos": omitidos}


def guardar_premios(texto):
    lista = []
    for ln in texto.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        n = 1
        m = re.match(r"^(\d+)\s*[xX]\s+(.+)$", ln)
        if m:
            n, ln = int(m.group(1)), m.group(2).strip()
        lista.extend([ln] * n)
    with WRITE_LOCK, db() as c:
        if cfg(c, "sorteo") == "1":
            raise ValueError("El sorteo ya se realizó; reinícialo para cambiar los premios")
        c.execute("DELETE FROM premios")
        c.executemany("INSERT INTO premios(nombre) VALUES(?)", [(p,) for p in lista])
    return len(lista)


def sortear(c):
    premios = [r["nombre"] for r in c.execute("SELECT nombre FROM premios ORDER BY id")]
    elegibles = [r["nomina"] for r in c.execute("SELECT nomina FROM empleados")]
    rnd = secrets.SystemRandom()
    rnd.shuffle(elegibles)
    rnd.shuffle(premios)
    c.execute("UPDATE empleados SET premio=NULL, rascado_en=NULL, pantalla_en=NULL")
    for nomina, premio in zip(elegibles, premios):
        c.execute("UPDATE empleados SET premio=? WHERE nomina=?", (premio, nomina))
    set_cfg(c, "sorteo", "1")
    set_cfg(c, "sorteo_en", now())
    return {"elegibles": len(elegibles), "premios": len(premios), "asignados": min(len(elegibles), len(premios))}


def resumen():
    with db() as c:
        one = lambda q: c.execute(q).fetchone()[0]
        return {
            "fase": cfg(c, "fase"), "url": cfg(c, "url"), "sorteo": cfg(c, "sorteo") == "1",
            "registrados": one("SELECT COUNT(*) FROM empleados"),
            "reclamados": one("SELECT COUNT(*) FROM empleados WHERE entregado_en IS NOT NULL"),
            "premios": one("SELECT COUNT(*) FROM premios"),
            "ganadores": one("SELECT COUNT(*) FROM empleados WHERE premio IS NOT NULL"),
            "rascados": one("SELECT COUNT(*) FROM empleados WHERE rascado_en IS NOT NULL"),
            "en_pantalla": one("SELECT COUNT(*) FROM empleados WHERE premio IS NOT NULL AND (pantalla_en IS NOT NULL OR rascado_en IS NOT NULL)"),
        }


def sorteo_publico():
    """Datos de la pantalla del sorteo: solo ganadores ya visibles (rascaron en su celular o los reveló el panel)."""
    out = {"fase": None, "sorteo": False, "total": 0, "mostrados": 0, "ganadores": []}
    with db() as c:
        out["fase"] = cfg(c, "fase")
        out["sorteo"] = cfg(c, "sorteo") == "1"
        if out["fase"] != "revelado" or not out["sorteo"]:
            return out
        rows = c.execute("SELECT boleto, nombre, departamento, premio, rascado_en, pantalla_en "
                         "FROM empleados WHERE premio IS NOT NULL").fetchall()
    out["total"] = len(rows)
    vis = []
    for r in rows:
        marcas = [t for t in (r["rascado_en"], r["pantalla_en"]) if t]
        if marcas:
            vis.append((min(marcas), r))
    vis.sort(key=lambda x: (x[0], x[1]["boleto"]), reverse=True)
    out["ganadores"] = [{"boleto": boleto_txt(r["boleto"]), "nombre": r["nombre"], "departamento": r["departamento"] or "",
                         "premio": r["premio"], "celular": bool(r["rascado_en"])} for _, r in vis]
    out["mostrados"] = len(vis)
    return out


def pantalla(accion, n=None):
    with WRITE_LOCK, db() as c:
        if cfg(c, "sorteo") != "1":
            raise ValueError("Primero abre el revelado para realizar el sorteo")
        if accion == "ocultar":
            c.execute("UPDATE empleados SET pantalla_en=NULL")
        elif accion in ("siguiente", "todos"):
            pend = [r["nomina"] for r in c.execute(
                "SELECT nomina FROM empleados WHERE premio IS NOT NULL AND pantalla_en IS NULL AND rascado_en IS NULL")]
            if accion == "siguiente":
                k = max(1, min(int(n or 1), 50))
                secrets.SystemRandom().shuffle(pend)
                pend = pend[:k]
            for nom in pend:
                c.execute("UPDATE empleados SET pantalla_en=? WHERE nomina=?", (now_ms(), nom))
        else:
            raise ValueError("Acción inválida")
    return resumen()


# ───────────────────────── HTML ─────────────────────────
CSS = """
@font-face{font-family:"Roboto";src:url("static/roboto.woff2") format("woff2");font-weight:100 900;font-display:swap}
@font-face{font-family:"Pacifico";src:url("static/pacifico.woff2") format("woff2");font-display:swap}
*{box-sizing:border-box}
body{margin:0;font-family:"Roboto",Arial,sans-serif;color:#333133;min-height:100vh;overflow-x:hidden;
 background:radial-gradient(ellipse at 50% 0%,#0a55d6 0%,#003ca6 45%,#01297a 100%) fixed}
.wrap{max-width:460px;margin:0 auto;padding:54px 18px 28px;position:relative;z-index:2}
.pac{font-family:"Pacifico",cursive;font-weight:400}
.card{background:#fff;border-radius:30px 30px 18px 18px;padding:0 24px 26px;box-shadow:0 14px 34px rgba(0,0,0,.35);text-align:center;overflow:hidden}
.cane{height:10px;margin:0 -24px 14px;background:repeating-linear-gradient(135deg,#db0632 0 12px,#fff 12px 24px)}
.logo{width:92px;height:auto;display:block;margin:4px auto 0}
.titulo{font-family:"Pacifico",cursive;font-size:34px;line-height:1.15;color:#db0632;margin:2px 0 0}
.sub{font-size:13px;letter-spacing:2px;text-transform:uppercase;font-weight:700;color:#003ca6;margin:2px 0 16px}
h2{font-size:18px;margin:0 0 10px;color:#003ca6}h1{font-size:22px;margin:0 0 6px;color:#003ca6}
p{margin:8px 0;line-height:1.45}.muted{color:#7c8ba0;font-size:14px}
input[type=text],input[type=number],input[type=password],textarea{width:100%;padding:14px;font-size:20px;font-family:inherit;border:2px solid #cfd8e3;border-radius:30px;text-align:center;outline:none;color:#333133}
input:focus,textarea:focus{border-color:#003ca6}
textarea{font-size:14px;text-align:left;min-height:120px;border-radius:16px}
button{width:100%;padding:15px;margin-top:12px;font-size:17px;font-weight:700;font-family:inherit;border:0;border-radius:30px;background:#db0632;color:#fff;cursor:pointer;box-shadow:0 4px 0 #a50324}
button:active{transform:translateY(2px);box-shadow:0 2px 0 #a50324}
button.sec{background:#e9ebee;color:#003ca6;box-shadow:0 4px 0 #cfd4da}button:disabled{opacity:.5}
.err{color:#db0632;font-weight:700}.ok{color:#23b557;font-weight:700;font-size:18px}
.nombre{font-size:19px;font-weight:700;margin:10px 0;color:#003ca6}
.hide{display:none}
.pie{text-align:center;color:#fff;opacity:.85;font-size:13px;margin-top:16px}
/* boleto dorado */
.ticket{position:relative;margin:12px auto;padding:16px 10px 14px;border-radius:16px;border:3px dashed #db0632;
 background:linear-gradient(135deg,#ffd52f 0%,#ffeb99 50%,#ffd52f 100%);box-shadow:0 6px 16px rgba(165,3,36,.25)}
.ticket:before,.ticket:after{content:"";position:absolute;top:50%;width:22px;height:22px;margin-top:-11px;background:#fff;border-radius:50%}
.ticket:before{left:-14px}.ticket:after{right:-14px}
.t-top{font-size:12px;letter-spacing:2px;font-weight:700;color:#a50324}
.boleto{font-size:64px;font-weight:700;color:#003ca6;letter-spacing:3px;line-height:1.1;text-shadow:2px 2px 0 rgba(255,255,255,.7)}
.ticket .nombre{margin:4px 0 0;font-size:16px;color:#7a1226}
/* rascar */
#rasca{position:relative;width:300px;height:170px;margin:14px auto;border-radius:16px;overflow:hidden;background:linear-gradient(135deg,#fffbe6,#fff);border:3px dashed #db0632}
#premio{position:absolute;left:0;right:0;top:0;bottom:0;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:10px;font-size:22px;font-weight:700;color:#003ca6}
#premio .fel{font-family:"Pacifico",cursive;font-weight:400;font-size:26px;color:#db0632;margin-bottom:4px}
#cv{position:absolute;left:0;top:0;width:100%;height:100%;touch-action:none;cursor:pointer}
/* luces y nieve */
.lights{position:fixed;top:0;left:0;right:0;height:40px;z-index:5;pointer-events:none;display:flex;justify-content:space-around;
 background:linear-gradient(#0a1f4d,#0a1f4d) 0 4px/100% 2px no-repeat}
.lights i{display:block;width:12px;height:18px;margin-top:5px;border-radius:50% 50% 50% 50%/55% 55% 45% 45%;animation:tw 1.6s ease-in-out infinite}
.lights i:nth-child(4n+1){background:#db0632;box-shadow:0 0 10px 3px rgba(219,6,50,.7)}
.lights i:nth-child(4n+2){background:#ffd52f;box-shadow:0 0 10px 3px rgba(255,213,47,.7);animation-delay:.4s}
.lights i:nth-child(4n+3){background:#23b557;box-shadow:0 0 10px 3px rgba(35,181,87,.7);animation-delay:.8s}
.lights i:nth-child(4n){background:#00a6dc;box-shadow:0 0 10px 3px rgba(0,166,220,.7);animation-delay:1.2s}
@keyframes tw{0%,100%{opacity:1}50%{opacity:.35}}
.snow{position:fixed;left:0;top:0;right:0;bottom:0;z-index:1;pointer-events:none;overflow:hidden}
.snow b{position:absolute;top:-30px;color:#fff;font-weight:400;animation:fall linear infinite}
@keyframes fall{0%{transform:translate(0,-30px)}50%{transform:translate(24px,52vh)}100%{transform:translate(-12px,108vh)}}
.confeti{position:fixed;left:0;top:0;right:0;bottom:0;z-index:20;pointer-events:none;overflow:hidden}
.confeti i{position:absolute;top:-16px;width:9px;height:14px;animation:cae linear forwards}
@keyframes cae{to{transform:translateY(112vh) rotate(720deg)}}
@media (prefers-reduced-motion:reduce){.snow b,.lights i,.confeti i{animation:none}}
"""

LUCES = '<div class="lights">' + "<i></i>" * 16 + "</div>"

NIEVE_JS = """(function(){if(window.matchMedia&&matchMedia('(prefers-reduced-motion: reduce)').matches)return;
var f=document.createElement('div');f.className='snow';document.body.appendChild(f);
for(var i=0;i<26;i++){var s=document.createElement('b');s.textContent='\\u2744';
s.style.left=(Math.random()*100)+'%';s.style.fontSize=(10+Math.random()*16)+'px';
s.style.animationDuration=(9+Math.random()*9)+'s';s.style.animationDelay=(-Math.random()*16)+'s';
s.style.opacity=0.5+Math.random()*0.5;f.appendChild(s);}})();"""

PUBLICA = """<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"><base href="%BASE%">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#003ca6">
<title>Posada Navideña · Mr Lucky</title><style>%CSS%</style></head><body>%LUCES%
<div class="wrap"><div class="card"><div class="cane"></div>
<img class="logo" src="static/logo.png" alt="Mr. Lucky">
<div class="titulo">Posada Navideña</div><div class="sub">Rifa de boletos</div>
<div id="cerrada" class="hide"><p style="font-size:42px;margin:0">🎄</p><p>Aún no inicia la entrega de boletos.</p><p class="muted">Esta pantalla se actualizará sola.</p></div>
<div id="paso1" class="hide">
 <p id="instr">Escribe tu número de nómina</p>
 <input type="number" id="nomina" inputmode="numeric" placeholder="Nómina" autocomplete="off">
 <button id="b1">Continuar</button>
 <p id="msg1" class="err"></p>
</div>
<div id="paso2" class="hide">
 <p class="muted">¿Eres tú?</p><div class="nombre" id="nom"></div>
 <button id="b2">Sí, soy yo</button><button class="sec" id="b2n">No, corregir</button>
 <p id="msg2" class="err"></p>
</div>
<div id="paso3" class="hide">
 <p class="ok">🎁 ¡Tu boleto está listo!</p>
 <div class="ticket"><div class="t-top">🎄 BOLETO NAVIDEÑO 🎄</div><div class="boleto" id="bol"></div><div class="nombre" id="nom3"></div></div>
 <p>Conserva este número. Cuando los organizadores avisen, vuelve a escanear el QR para rascar tu boleto.</p>
</div>
<div id="paso4" class="hide">
 <div class="nombre" id="nom4"></div><p class="muted">BOLETO No. <b id="bol4"></b></p>
 <p id="txt4">¡Rasca tu boleto para descubrir tu premio!</p>
 <div id="rasca"><div id="premio"></div><canvas id="cv" width="300" height="170"></canvas></div>
</div>
</div><div class="pie">Mr Lucky · Posada Navideña 2026 🎄</div></div>
<script>
var $=function(i){return document.getElementById(i)};
var nomina=null,fase='cerrada',pasoActual='';
function mostrar(id){['cerrada','paso1','paso2','paso3','paso4'].forEach(function(x){$(x).classList.toggle('hide',x!==id)});pasoActual=id;}
function post(u,b){return fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})}).then(function(r){return r.json()});}
function estado(){return fetch('api/estado').then(function(r){return r.json()}).then(function(e){
  fase=e.fase;
  if(fase==='cerrada'){if(pasoActual!=='cerrada')mostrar('cerrada');}
  else if(pasoActual===''||pasoActual==='cerrada'){
    $('instr').textContent=fase==='revelado'?'Escribe tu número de nómina para rascar tu boleto':'Escribe tu número de nómina para recibir tu boleto';
    mostrar('paso1');}
  }).catch(function(){});}
$('b1').onclick=function(){
  var n=$('nomina').value.trim();if(!n){return;}
  $('b1').disabled=true;$('msg1').textContent='';
  post('api/identificar',{nomina:n}).then(function(r){
    $('b1').disabled=false;
    if(!r.ok){$('msg1').textContent=r.msg;return;}
    nomina=n;$('nom').textContent=r.nombre;mostrar('paso2');
  }).catch(function(){$('b1').disabled=false;$('msg1').textContent='Sin conexión. Intenta de nuevo.';});};
$('nomina').onkeydown=function(e){if(e.key==='Enter')$('b1').click();};
$('b2n').onclick=function(){mostrar('paso1');};
$('b2').onclick=function(){
  $('b2').disabled=true;$('msg2').textContent='';
  var url=fase==='revelado'?'api/premio':'api/reclamar';
  post(url,{nomina:nomina}).then(function(r){
    $('b2').disabled=false;
    if(!r.ok){$('msg2').textContent=r.msg;return;}
    try{localStorage.setItem('nomina',nomina);}catch(e){}
    if(fase==='revelado'){rascar(r);}else{$('nom3').textContent=r.nombre;$('bol').textContent=r.boleto;mostrar('paso3');}
  }).catch(function(){$('b2').disabled=false;$('msg2').textContent='Sin conexión. Intenta de nuevo.';});};
function esc(t){var d=document.createElement('div');d.textContent=t;return d.innerHTML;}
function textoPremio(r){return r.premio?'<div class="fel">¡Felicidades!</div><div style="font-size:14px;font-weight:400">🎁 Ganaste</div>'+esc(r.premio):'<div style="font-size:34px">🎄</div><div class="fel" style="font-size:24px">¡Feliz Navidad!</div><div style="font-size:14px;font-weight:400">Gracias por participar</div>';}
function confeti(){var c=['#db0632','#ffd52f','#00a6dc','#23b557','#ffffff'];var box=document.createElement('div');box.className='confeti';document.body.appendChild(box);
  for(var i=0;i<70;i++){var p=document.createElement('i');p.style.left=(Math.random()*100)+'%';p.style.background=c[i%5];p.style.animationDuration=(2+Math.random()*2.5)+'s';p.style.animationDelay=(Math.random()*0.8)+'s';box.appendChild(p);}
  setTimeout(function(){box.remove();},6500);}
function rascar(r){
  $('nom4').textContent=r.nombre;$('bol4').textContent=r.boleto;$('premio').innerHTML=textoPremio(r);mostrar('paso4');
  var cv=$('cv'),ctx=cv.getContext('2d');
  if(r.rascado){cv.style.display='none';$('txt4').textContent=r.premio?'¡Este es tu premio!':'Resultado de tu boleto';return;}
  var g=ctx.createLinearGradient(0,0,300,170);g.addColorStop(0,'#b8c4d6');g.addColorStop(0.5,'#f4f7fb');g.addColorStop(1,'#9fb0c8');
  ctx.fillStyle=g;ctx.fillRect(0,0,300,170);
  ctx.fillStyle='rgba(0,60,166,0.18)';ctx.font='26px Arial';ctx.textAlign='center';
  for(var y=22;y<170;y+=44){for(var x=((y-22)%88===0?25:55);x<300;x+=60){ctx.fillText('\u2744',x,y+8);}}
  ctx.fillStyle='#003ca6';ctx.font='bold 24px Roboto,Arial';ctx.fillText('RASCA AQUÍ',150,92);ctx.font='22px Arial';ctx.fillText('🎁',150,128);
  var down=false,hecho=false;
  function pos(e){var b=cv.getBoundingClientRect();var p=e.touches?e.touches[0]:e;return[(p.clientX-b.left)*300/b.width,(p.clientY-b.top)*170/b.height];}
  function raya(e){if(!down||hecho)return;e.preventDefault();var p=pos(e);ctx.globalCompositeOperation='destination-out';ctx.beginPath();ctx.arc(p[0],p[1],20,0,7);ctx.fill();}
  function medir(){var d=ctx.getImageData(0,0,300,170).data,t=0,v=0;for(var i=3;i<d.length;i+=160){t++;if(d[i]<20)v++;}return v/t;}
  function fin(){down=false;if(hecho)return;if(medir()>0.45){hecho=true;cv.style.transition='opacity .6s';cv.style.opacity=0;
    setTimeout(function(){cv.style.display='none';},650);$('txt4').textContent=r.premio?'¡Este es tu premio!':'Resultado de tu boleto';
    post('api/rascado',{nomina:nomina});if(r.premio)confeti();}}
  cv.onmousedown=cv.ontouchstart=function(e){down=true;raya(e);};
  cv.onmousemove=cv.ontouchmove=raya;cv.onmouseup=cv.onmouseleave=cv.ontouchend=fin;}
estado();setInterval(estado,8000);
try{var g0=localStorage.getItem('nomina');if(g0)$('nomina').value=g0;}catch(e){}
%NIEVE%
</script></body></html>""".replace("%CSS%", CSS).replace("%LUCES%", LUCES).replace("%NIEVE%", NIEVE_JS)

PANTALLA_QR = """<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"><base href="%BASE%"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>QR · Posada Navideña</title><style>%CSS%
body{display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;color:#fff;padding-top:5vmin;height:100vh}
.lg{height:9vmin;margin:0}.tt{font-family:"Pacifico",cursive;font-size:7vmin;color:#ffd52f;margin:1vmin 0 0;text-shadow:0 .5vmin 0 rgba(0,0,0,.25)}
.st{font-size:2.4vmin;letter-spacing:.5vmin;text-transform:uppercase;font-weight:700;margin:0 0 2vmin}
.qb{background:#fff;padding:2.4vmin;border-radius:3.5vmin;border:1.2vmin solid transparent;
 background:linear-gradient(#fff,#fff) padding-box,repeating-linear-gradient(135deg,#db0632 0 2vmin,#fff 2vmin 4vmin) border-box}
.qb img{width:42vmin;height:42vmin;display:block}
#s{font-size:4vmin;font-weight:700;margin:2.4vmin 0 0}#u{font-size:1.9vmin;opacity:.7;margin:.8vmin 0 0}
</style></head><body>%LUCES%
<img class="lg" src="static/logo-blanco.png" alt="Mr. Lucky">
<div class="tt">Posada Navideña</div><div class="st">Rifa de boletos</div>
<div class="qb"><img id="q" src="qr.svg" alt="QR"></div>
<div id="s">Escanea el código</div><div id="u"></div>
<script>function r(){fetch('api/estado').then(function(x){return x.json()}).then(function(e){
var t={cerrada:'🎄 Muy pronto…',boletos:'📲 Escanea y obtén tu boleto',revelado:'🎁 ¡Escanea y rasca tu boleto!'};
document.getElementById('s').textContent=t[e.fase]||'';document.getElementById('u').textContent=e.url||'';}).catch(function(){});}
r();setInterval(r,5000);
%NIEVE%
</script></body></html>""".replace("%CSS%", CSS).replace("%LUCES%", LUCES).replace("%NIEVE%", NIEVE_JS)

PANTALLA_SORTEO = """<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"><base href="%BASE%"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sorteo · Posada Navideña</title><style>%CSS%
body{height:100vh;overflow:hidden;display:flex;flex-direction:column;color:#fff;padding:5.5vh 3vw 2vh}
.hd{display:flex;align-items:center;justify-content:space-between;gap:2vw;position:relative;z-index:2}
.hd img{height:9vh;display:block}
.hd .tt{font-family:"Pacifico",cursive;font-size:7vh;color:#ffd52f;line-height:1.1;text-shadow:0 .5vh 0 rgba(0,0,0,.25)}
.hd .st{font-size:2vh;letter-spacing:.4vh;text-transform:uppercase;font-weight:700;text-align:center}
.cnt{text-align:right;font-size:2.4vh;font-weight:700;min-width:16vw}
.cnt b{display:block;font-size:6.4vh;color:#ffd52f;line-height:1}
#espera{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;position:relative;z-index:2}
#espera .em{font-size:16vh;line-height:1}#espera .tx{font-family:"Pacifico",cursive;font-size:8vh;color:#ffd52f;margin-top:2vh}
#espera .tx2{font-size:3vh;opacity:.85;margin-top:1.5vh}
#grid{flex:1;display:grid;grid-template-columns:repeat(4,1fr);grid-template-rows:repeat(3,1fr);gap:1.6vh 1.2vw;margin-top:2.2vh;min-height:0;position:relative;z-index:2}
.g{display:flex;align-items:center;gap:1vw;background:rgba(255,255,255,.97);color:#003ca6;border-radius:2vh;padding:1.2vh 1vw;border-left:1vw solid #db0632;overflow:hidden;animation:pop .6s ease-out;box-shadow:0 .8vh 2vh rgba(0,0,0,.3)}
.gb{font-size:5.2vh;font-weight:900;color:#a50324;background:linear-gradient(135deg,#ffd52f,#ffeb99);border-radius:1.4vh;padding:.8vh .9vw;white-space:nowrap;letter-spacing:.2vh}
.gi{min-width:0;flex:1}.gn{font-size:2.3vh;font-weight:700;line-height:1.15}.gd{font-size:1.7vh;color:#7c8ba0;margin-top:.2vh}
.gp{font-size:2.6vh;font-weight:700;color:#db0632;margin-top:.5vh;line-height:1.15}
#grid.hide,#espera.hide{display:none}
#pg{text-align:center;font-size:2vh;opacity:.85;height:3vh;position:relative;z-index:2}
@keyframes pop{0%{transform:scale(.6);opacity:0}70%{transform:scale(1.05)}100%{transform:scale(1);opacity:1}}
#spot{position:fixed;left:0;top:0;right:0;bottom:0;z-index:12;background:radial-gradient(ellipse at 50% 30%,#0a55d6 0%,#01297a 80%);display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;opacity:0;pointer-events:none;transition:opacity .5s;padding:4vh 6vw}
#spot.on{opacity:1}
#spot .f{font-family:"Pacifico",cursive;font-size:10vh;color:#ffd52f}
#spot .b{font-size:6vh;font-weight:700;letter-spacing:.6vh;margin-top:1vh;color:#fff}
#spot .bn{font-size:26vh;font-weight:900;line-height:1;color:#ffd52f;text-shadow:0 1vh 0 rgba(0,0,0,.3)}
#spot .n{font-size:6.4vh;font-weight:700;margin-top:2vh}#spot .d{font-size:3.4vh;opacity:.85;margin-top:.5vh}
#spot .p{font-size:7vh;font-weight:900;color:#fff;background:#db0632;border-radius:5vh;padding:1.6vh 4vw;margin-top:3.5vh}
</style></head><body>%LUCES%
<div class="hd"><img src="static/logo-blanco.png" alt="Mr. Lucky"><div><div class="tt">Sorteo Posada Navideña</div><div class="st">Resultados de la rifa</div></div>
<div class="cnt"><span id="cl">Premios entregados</span><b id="cn">0</b></div></div>
<div id="espera"><div class="em">🎄</div><div class="tx" id="et">Muy pronto…</div><div class="tx2" id="et2">El sorteo comenzará en unos momentos</div></div>
<div id="grid" class="hide"></div><div id="pg"></div>
<div id="spot"><div class="f">¡Felicidades!</div><div class="b">BOLETO</div><div class="bn" id="sb"></div><div class="n" id="sn"></div><div class="d" id="sd"></div><div class="p" id="sp"></div></div>
<script>
var $=function(i){return document.getElementById(i)};
var vistos={},primera=true,lista=[],pag=0,cola=[],mostrando=false,PP=12;
function esc(t){var d=document.createElement('div');d.textContent=t==null?'':t;return d.innerHTML;}
function confeti(){var c=['#db0632','#ffd52f','#00a6dc','#23b557','#ffffff'];var box=document.createElement('div');box.className='confeti';document.body.appendChild(box);
 for(var i=0;i<110;i++){var p=document.createElement('i');p.style.left=(Math.random()*100)+'%';p.style.background=c[i%5];p.style.animationDuration=(2+Math.random()*3)+'s';p.style.animationDelay=(Math.random()*1)+'s';box.appendChild(p);}
 setTimeout(function(){box.remove();},7000);}
function render(){
 var np=Math.max(1,Math.ceil(lista.length/PP));if(pag>=np)pag=0;
 var h='';lista.slice(pag*PP,pag*PP+PP).forEach(function(g){
  h+='<div class="g"><div class="gb">'+esc(g.boleto)+'</div><div class="gi"><div class="gn">'+esc(g.nombre)+'</div><div class="gd">'+esc(g.departamento)+'</div><div class="gp">🎁 '+esc(g.premio)+'</div></div></div>';});
 $('grid').innerHTML=h;
 $('pg').textContent=np>1?('Página '+(pag+1)+' de '+np+' · los más recientes primero'):'';}
function spot(){
 if(mostrando||!cola.length)return;
 var g=cola.shift();mostrando=true;
 $('sb').textContent=g.boleto;$('sn').textContent=g.nombre;$('sd').textContent=g.departamento;$('sp').textContent='🎁 '+g.premio;
 $('spot').classList.add('on');confeti();
 setTimeout(function(){$('spot').classList.remove('on');setTimeout(function(){mostrando=false;pag=0;render();spot();},600);},7000);}
function poll(){fetch('api/sorteo').then(function(r){return r.json()}).then(function(s){
 var activo=s.fase==='revelado'&&s.sorteo,gan=s.ganadores||[];
 $('cn').textContent=activo?(s.mostrados+' de '+s.total):'—';
 var act={},nuevos=[];gan.forEach(function(g){act[g.boleto]=1;if(!vistos[g.boleto])nuevos.push(g);});vistos=act;
 if(!primera&&nuevos.length&&nuevos.length<=4){cola=cola.concat(nuevos.reverse());}
 primera=false;
 if(!activo||!gan.length){
  $('espera').classList.remove('hide');$('grid').classList.add('hide');$('pg').textContent='';
  $('et').textContent=activo?'¡Que comience el sorteo!':'Muy pronto…';
  $('et2').textContent=activo?'Los ganadores aparecerán aquí':'El sorteo comenzará en unos momentos';
  lista=[];
 }else{
  $('espera').classList.add('hide');$('grid').classList.remove('hide');
  lista=gan;if(!mostrando){if(nuevos.length)pag=0;render();}
 }
 spot();
}).catch(function(){});}
poll();setInterval(poll,3000);
setInterval(function(){if(!mostrando&&lista.length>PP){pag=(pag+1)%Math.ceil(lista.length/PP);render();}},10000);
%NIEVE%
</script></body></html>""".replace("%CSS%", CSS).replace("%LUCES%", LUCES).replace("%NIEVE%", NIEVE_JS)

ADMIN = """<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"><base href="%BASE%"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Admin Rifa</title><style>%CSS%
.wrap{max-width:720px}.card{text-align:left;margin-bottom:16px}.row{display:flex;gap:10px;flex-wrap:wrap}.row button{flex:1;min-width:150px}
.kv{display:grid;grid-template-columns:1fr 1fr;gap:6px 16px}.kv b{color:#E07B1A;font-size:20px}pre{background:#f1f5f9;padding:10px;border-radius:8px;white-space:pre-wrap;font-size:13px}
button.act{background:#15803d}button.danger{background:#b91c1c}.card{padding-top:22px}#login .cane{margin-top:-22px}.adm{display:flex;align-items:center;gap:14px;margin:0 0 16px;color:#fff}.adm img{height:54px}.adm .pac{font-size:26px;color:#ffd52f;line-height:1.1}.adm small{display:block;font-family:Roboto,Arial;font-size:12px;letter-spacing:2px;text-transform:uppercase;color:#fff;opacity:.85}
</style></head><body>%LUCES%<div class="wrap">
<div class="adm"><img src="static/logo-blanco.png" alt="Mr. Lucky"><div><div class="pac">Posada Navideña</div><small>Administración de la rifa</small></div></div>
<div id="login" class="card"><div class="cane"></div><h1>Acceso</h1><input type="password" id="pw" placeholder="Contraseña"><button id="bl">Entrar</button><p id="el" class="err"></p></div>
<div id="panel" class="hide">
<div class="card"><h2>Estado</h2><div class="kv" id="kv"></div><p id="faseTxt" class="muted"></p></div>
<div class="card"><h2>1. Cargar participantes con boleto</h2><p class="muted">CSV exportado desde la app: «Participantes con boleto (.csv)». Se puede cargar varias veces; no duplica.</p>
<input type="file" id="f1" accept=".csv,text/csv"><button id="bi">Cargar CSV</button><pre id="ri" class="hide"></pre></div>
<div class="card"><h2>2. Premios</h2><p class="muted">Un premio por línea. Para repetir: «5x Nombre del premio».</p>
<textarea id="tp" placeholder="Pantalla 50 pulgadas&#10;5x Tarjeta de regalo $500"></textarea><button id="bp">Guardar premios</button><pre id="rp" class="hide"></pre></div>
<div class="card"><h2>3. Control del evento</h2><div class="row">
<button class="sec" data-f="cerrada">Cerrar (en espera)</button><button class="act" data-f="boletos">Abrir entrega de boletos</button><button class="danger" data-f="revelado">Abrir revelado (sortea)</button></div>
<p class="muted">«Abrir revelado» realiza el sorteo al azar entre todos los participantes registrados (hayan reclamado su boleto o no) y no se puede repetir.</p><pre id="rf" class="hide"></pre></div>
<div class="card"><h2>4. Pantalla del evento y resultados</h2><div class="row"><button class="sec" onclick="window.open('qr','_blank')">Abrir pantalla con QR</button>
<button class="sec" onclick="location='admin/api/ganadores.csv'">Descargar resultados (.csv)</button></div>
<p class="muted">URL que lleva el QR (debe ser accesible desde los teléfonos):</p><input type="text" id="url" style="font-size:15px"><button id="bu" class="sec">Guardar URL</button></div>
<div class="card"><h2>5. Pantalla del sorteo (proyector)</h2><div class="row"><button class="sec" onclick="window.open('sorteo','_blank')">Abrir pantalla del sorteo</button></div>
<p class="muted">Quien rasca su boleto en el celular aparece solo en la pantalla. Para quienes no tienen celular, revela ganadores desde aquí:</p>
<div class="row"><button class="act" data-p="siguiente" data-n="1">Revelar 1 ganador</button><button class="act" data-p="siguiente" data-n="5">Revelar 5</button><button class="act" data-p="todos">Revelar todos</button></div>
<div class="row"><button class="sec" data-p="ocultar">Ocultar los revelados desde aquí</button></div><pre id="rpa" class="hide"></pre></div>
<div class="card"><h2>Reiniciar sorteo</h2><p class="muted">Borra premios asignados y resultados de rascado. Los boletos se conservan.</p><button id="br" class="danger">Reiniciar sorteo</button></div>
</div></div><script>
var $=function(i){return document.getElementById(i)};
function api(u,b,m){return fetch(u,{method:m||'POST',headers:{'Content-Type':'application/json'},body:b===undefined?undefined:JSON.stringify(b)}).then(function(r){if(r.status===401){location.reload();}return r.json()});}
function show(id,o){var e=$(id);e.classList.remove('hide');e.textContent=typeof o==='string'?o:JSON.stringify(o,null,1);}
function cargar(){fetch('admin/api/resumen').then(function(r){return r.json()}).then(function(s){
 $('kv').innerHTML='<span>Boletos registrados</span><b>'+s.registrados+'</b><span>Ya reclamaron su boleto</span><b>'+s.reclamados+'</b><span>Premios cargados</span><b>'+s.premios+'</b><span>Ganadores asignados</span><b>'+s.ganadores+'</b><span>Ya rascaron</span><b>'+s.rascados+'</b><span>Visibles en la pantalla</span><b>'+s.en_pantalla+' de '+s.ganadores+'</b><span>Sorteo realizado</span><b>'+(s.sorteo?'Sí':'No')+'</b>';
 $('faseTxt').textContent='Fase actual: '+({cerrada:'en espera',boletos:'entrega de boletos',revelado:'revelado'}[s.fase]);if(document.activeElement!==$('url'))$('url').value=s.url;});}
$('bl').onclick=function(){api('admin/login',{password:$('pw').value}).then(function(r){if(r.ok){location.reload();}else{$('el').textContent='Contraseña incorrecta';}});};
$('pw').onkeydown=function(e){if(e.key==='Enter')$('bl').click();};
$('bi').onclick=function(){var f=$('f1').files[0];if(!f){return;}var rd=new FileReader();rd.onload=function(){api('admin/api/importar',{csv:rd.result}).then(function(r){show('ri',r);cargar();});};rd.readAsText(f,'utf-8');};
$('bp').onclick=function(){api('admin/api/premios',{texto:$('tp').value}).then(function(r){show('rp',r);cargar();});};
$('bu').onclick=function(){api('admin/api/url',{url:$('url').value}).then(function(r){show('rf',r);cargar();});};
$('br').onclick=function(){if(confirm('¿Reiniciar el sorteo? Se borran los premios asignados.'))api('admin/api/reiniciar',{}).then(function(r){show('rf',r);cargar();});};
document.querySelectorAll('[data-f]').forEach(function(b){b.onclick=function(){var f=b.getAttribute('data-f');
 if(f==='revelado'&&!confirm('Se realizará el sorteo entre todos los participantes registrados. ¿Continuar?'))return;
 api('admin/api/fase',{fase:f}).then(function(r){show('rf',r);cargar();});};});
document.querySelectorAll('[data-p]').forEach(function(b){b.onclick=function(){var a=b.getAttribute('data-p');
 if(a==='todos'&&!confirm('¿Mostrar a todos los ganadores en la pantalla?'))return;
 if(a==='ocultar'&&!confirm('¿Ocultar a los ganadores revelados desde aquí? Quienes rascaron en su celular seguirán visibles.'))return;
 api('admin/api/pantalla',{accion:a,n:parseInt(b.getAttribute('data-n')||'1',10)}).then(function(r){show('rpa',r);cargar();});};});
fetch('admin/api/resumen').then(function(r){if(r.status===401){$('login').classList.remove('hide');}else{$('panel').classList.remove('hide');cargar();setInterval(cargar,5000);}});
</script></body></html>""".replace("%CSS%", CSS).replace("%LUCES%", LUCES)

# ───────────────────────── HTTP ─────────────────────────
class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    request_queue_size = 256
    allow_reuse_address = True


class H(BaseHTTPRequestHandler):
    server_version = "RifaPosada"

    def log_message(self, fmt, *args):
        pass

    def _ip(self):
        ip = self.client_address[0]
        if ip == "127.0.0.1":
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if re.match(r"^[0-9a-fA-F:.]{3,45}$", xff):
                return xff
        return ip

    def _base(self):
        b = self.headers.get("X-Rifa-Base") if self.client_address[0] == "127.0.0.1" else None
        return b if b and re.match(r"^/([A-Za-z0-9._-]+/)+$", b) and ".." not in b else "/"

    STATIC = {"logo.png": "image/png", "logo-blanco.png": "image/png",
              "roboto.woff2": "font/woff2", "pacifico.woff2": "font/woff2"}

    def _send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if "Cache-Control" not in (extra or {}):
            self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200, extra=None):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8", extra)

    def _body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 5 * 1024 * 1024:
            raise ValueError("Cuerpo demasiado grande")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def _es_admin(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "adm" and v in SESSIONS:
                return True
        return False

    def do_GET(self):
        p = self.path.split("?")[0]
        try:
            if p == "/":
                self._send(200, PUBLICA.replace("%BASE%", self._base()))
            elif p == "/api/estado":
                with db() as c:
                    self._json({"fase": cfg(c, "fase"), "url": cfg(c, "url")})
            elif p == "/api/sorteo":
                self._json(sorteo_publico())
            elif p == "/sorteo":
                self._send(200, PANTALLA_SORTEO.replace("%BASE%", self._base()))
            elif p.startswith("/static/") and p[8:] in self.STATIC:
                with open(os.path.join(BASE, "static", p[8:]), "rb") as f:
                    self._send(200, f.read(), self.STATIC[p[8:]], {"Cache-Control": "public, max-age=86400"})
            elif p == "/qr":
                self._send(200, PANTALLA_QR.replace("%BASE%", self._base()))
            elif p == "/qr.svg":
                with db() as c:
                    url = cfg(c, "url")
                buf = io.BytesIO()
                segno.make(url, error="m").save(buf, kind="svg", scale=10, border=1)
                self._send(200, buf.getvalue(), "image/svg+xml")
            elif p == "/admin":
                self._send(200, ADMIN.replace("%BASE%", self._base()))
            elif p.startswith("/admin/api/"):
                if not self._es_admin():
                    return self._json({"ok": False}, 401)
                if p == "/admin/api/resumen":
                    self._json(resumen())
                elif p == "/admin/api/ganadores.csv":
                    out = io.StringIO()
                    w = csv.writer(out)
                    w.writerow(["boleto", "nomina", "nombre", "departamento", "premio", "reclamo_boleto", "rasco"])
                    with db() as c:
                        for r in c.execute("SELECT * FROM empleados WHERE premio IS NOT NULL ORDER BY premio, boleto"):
                            w.writerow([boleto_txt(r["boleto"]), r["nomina"], r["nombre"], r["departamento"],
                                        r["premio"], r["entregado_en"], r["rascado_en"] or ""])
                    self._send(200, "﻿" + out.getvalue(), "text/csv; charset=utf-8",
                               {"Content-Disposition": "attachment; filename=resultados_rifa.csv"})
                else:
                    self._json({"ok": False}, 404)
            else:
                self._send(404, "No encontrado", "text/plain; charset=utf-8")
        except Exception as e:  # noqa
            self._json({"ok": False, "msg": "Error: %s" % e}, 500)

    def do_POST(self):
        p = self.path.split("?")[0]
        try:
            d = self._body_json()
            if p == "/admin/login":
                ip = self._ip()
                if login_bloqueado(ip):
                    return self._json({"ok": False, "msg": "Demasiados intentos. Espera 10 minutos."}, 429)
                if secrets.compare_digest(str(d.get("password", "")), admin_password()):
                    t = secrets.token_hex(16)
                    SESSIONS.add(t)
                    FALLOS.pop(ip, None)
                    return self._json({"ok": True}, extra={"Set-Cookie": "adm=%s; Path=%s; HttpOnly; SameSite=Strict" % (t, self._base())})
                registrar_fallo(ip)
                time.sleep(1)
                return self._json({"ok": False}, 401)
            if p.startswith("/admin/api/"):
                if not self._es_admin():
                    return self._json({"ok": False}, 401)
                return self._admin_post(p, d)
            return self._publico(p, d)
        except ValueError as e:
            self._json({"ok": False, "msg": str(e)}, 400)
        except Exception as e:  # noqa
            self._json({"ok": False, "msg": "Error: %s" % e}, 500)

    def _admin_post(self, p, d):
        if p == "/admin/api/importar":
            return self._json({"ok": True, **importar_csv(d.get("csv", ""))})
        if p == "/admin/api/premios":
            return self._json({"ok": True, "premios": guardar_premios(d.get("texto", ""))})
        if p == "/admin/api/pantalla":
            return self._json({"ok": True, **pantalla(d.get("accion"), d.get("n"))})
        if p == "/admin/api/url":
            u = str(d.get("url", "")).strip()
            if not u.startswith("http"):
                raise ValueError("La URL debe empezar con http:// o https://")
            with WRITE_LOCK, db() as c:
                set_cfg(c, "url", u)
            return self._json({"ok": True, "url": u})
        if p == "/admin/api/fase":
            f = d.get("fase")
            if f not in ("cerrada", "boletos", "revelado"):
                raise ValueError("Fase inválida")
            with WRITE_LOCK, db() as c:
                res = {"ok": True, "fase": f}
                if f == "revelado" and cfg(c, "sorteo") != "1":
                    if c.execute("SELECT COUNT(*) FROM premios").fetchone()[0] == 0:
                        raise ValueError("Primero carga la lista de premios")
                    res["sorteo"] = sortear(c)
                set_cfg(c, "fase", f)
            return self._json(res)
        if p == "/admin/api/reiniciar":
            with WRITE_LOCK, db() as c:
                c.execute("UPDATE empleados SET premio=NULL, rascado_en=NULL, pantalla_en=NULL")
                set_cfg(c, "sorteo", "0")
                set_cfg(c, "fase", "boletos")
            return self._json({"ok": True, "msg": "Sorteo reiniciado; fase: entrega de boletos"})
        self._json({"ok": False}, 404)

    def _publico(self, p, d):
        try:
            nomina = int(str(d.get("nomina", "")).strip())
        except ValueError:
            return self._json({"ok": False, "msg": "Escribe solo números"})
        with db() as c:
            e = c.execute("SELECT * FROM empleados WHERE nomina=?", (nomina,)).fetchone()
            fase = cfg(c, "fase")
        if p == "/api/identificar":
            if not e:
                return self._json({"ok": False, "msg": "No encontramos tu registro. Acércate con el personal del evento para confirmar tu asistencia."})
            return self._json({"ok": True, "nombre": enmascarar(e["nombre"])})
        if not e:
            return self._json({"ok": False, "msg": "No encontramos tu registro."})
        if p == "/api/reclamar":
            if e["entregado_en"] is None:
                if fase != "boletos":
                    return self._json({"ok": False, "msg": "La entrega de boletos no está abierta."})
                with WRITE_LOCK, db() as c:
                    c.execute("UPDATE empleados SET entregado_en=? WHERE nomina=? AND entregado_en IS NULL", (now(), nomina))
            return self._json({"ok": True, "nombre": enmascarar(e["nombre"]), "boleto": boleto_txt(e["boleto"])})
        if p == "/api/premio":
            if fase != "revelado":
                return self._json({"ok": False, "msg": "Aún no se abre el revelado. Espera el aviso de los organizadores."})
            return self._json({"ok": True, "nombre": enmascarar(e["nombre"]), "boleto": boleto_txt(e["boleto"]),
                               "premio": e["premio"], "rascado": e["rascado_en"] is not None})
        if p == "/api/rascado":
            with WRITE_LOCK, db() as c:
                c.execute("UPDATE empleados SET rascado_en=? WHERE nomina=? AND premio IS NOT NULL AND rascado_en IS NULL",
                          (now_ms(), nomina))
            return self._json({"ok": True})
        self._json({"ok": False}, 404)


if __name__ == "__main__":
    init_db()
    admin_password()
    srv = Server(("0.0.0.0", PORT), H)
    print("Rifa Posada escuchando en el puerto %d" % PORT, flush=True)
    srv.serve_forever()
