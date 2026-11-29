'use strict';
const tg = window.Telegram?.WebApp;
tg?.ready(); tg?.expand();
const $ = id => document.getElementById(id);
const suits = ['♠','♥','♦','♣'], ranks = ['6','7','8','9','10','В','Д','К','Т'];
let state = null, target = null, busy = false, polling = false;
let pollTask = null;
const text = (node, value) => { node.textContent = value; return node; };
const el = (tag, value, cls) => {const n=document.createElement(tag); if(value!==undefined)n.textContent=value; if(cls)n.className=cls; return n;};
function error(message) {$('error').hidden=!message; $('error').textContent=message || '';}
async function api(body) {
  if(!tg?.initData) throw Error('Откройте приложение через кнопку «Играть» в личном чате @Footballbozibot.');
  const response=await fetch('/api/game',{method:'POST',headers:{'Content-Type':'application/json','X-Telegram-Init-Data':tg.initData},body:JSON.stringify(body),signal:AbortSignal.timeout(15000)});
  const data=await response.json(); if(!response.ok)throw Error(data.error || 'Сервер временно недоступен.');
  text($('connection'),'На связи'); return data;
}
async function action(op, extra={}) {
  if(busy)return;
  // Keep the stamp of the cards actually clicked, even if polling changes the round.
  const intent={op,code:state?.code,revision:state?.revision,deal:state?.deal,stamp:state?.stamp,...extra};
  busy=true; document.body.classList.add('working'); error('');
  try { if(pollTask)await pollTask; const data=await api(intent);
    target=null; if(data.closed){state=null;await menu();}else{state=data;render();}
  }catch(e){error(e.message); if(state)await refresh();}
  finally{busy=false;document.body.classList.remove('working');}
}
function button(label, fn, cls) {const b=el('button',label,cls);b.onclick=fn;return b;}
function card(c, fn, legal=false) {
  const b=button('',fn || (()=>{}),'card'+([1,2].includes(Math.floor(c/9))?' red':'')+(legal?' legal':''));
  b.setAttribute('aria-label',ranks[c%9]+suits[Math.floor(c/9)]);
  b.append(el('span',ranks[c%9]),el('span',suits[Math.floor(c/9)],'suit'),el('span',ranks[c%9],'corner'));
  b.disabled=!fn;return b;
}
function render() {
  const s=state; $('menu').hidden=true;$('room').hidden=false;
  text($('mode-name'),s.lesson?'УЧЕБНАЯ СЕРИЯ':s.solo?'С КОМПЬЮТЕРАМИ':'ИГРА С ДРУЗЬЯМИ');
  text($('room-title'),s.hand?'Партия '+s.number:'Собираем команды');
  text($('copy'),'Код: '+s.code);$('close').hidden=s.host!==s.you;
  $('lesson').hidden=!s.lesson;$('lobby').hidden=!!s.hand;$('game').hidden=!s.hand;
  const progress=$('progress');progress.replaceChildren();
  (s.progress||[]).forEach((p,i)=>progress.append(el('div',`Команда ${i+1} · ${p}/10 · ${p===10?'Готово':p===9?'Д♠':ranks[p]}`)));
  if(!s.hand){
    const teams=$('teams');teams.replaceChildren();
    [0,1].forEach(t=>{const d=el('div');d.append(el('h3','Команда '+(t+1)));s.players.filter(p=>p.team===t).forEach(p=>d.append(el('p',p.name+(p.id===s.you?' (вы)':''))));d.append(button('Выбрать',()=>action('team',{team:t})));teams.append(d);});
    const waiting=s.players.filter(p=>p.team===null);if(waiting.length)teams.append(el('p','Выбирают команду: '+waiting.map(p=>p.name).join(', ')));
    $('start').hidden=s.host!==s.you;return;
  }
  const others=$('opponents');others.replaceChildren();
  s.players.filter(p=>p.id!==s.you).forEach(p=>{const d=el('div',undefined,'player'+(p.id===s.defender&&!s.finished?' defender':''));d.append(el('div',p.id<0?'🤖':p.name.slice(0,1),'avatar'),el('b',p.name),el('span',`Команда ${p.team+1} · ${p.count} карт`));const backs=el('div',undefined,'mini-backs');for(let i=0;i<Math.min(p.count,6);i++)backs.append(el('i'));d.append(backs);others.append(d);});
  const table=$('table');table.replaceChildren();
  if(target!==null && !(String(target) in s.defenses))target=null;
  if(target===null && Object.keys(s.defenses).length===1)target=Number(Object.keys(s.defenses)[0]);
  s.table.forEach(([a,b],i)=>{const pair=el('div',undefined,'pair');const selectable=String(i) in s.defenses;
    const c=card(a,selectable?()=>{target=i;render();}:null,selectable);if(target===i)c.classList.add('selected');pair.append(c);
    if(b!==null){const cover=card(b);cover.classList.add('covered');pair.append(cover);}table.append(pair);});
  $('empty-table').hidden=!!s.table.length;text($('trump'),ranks[s.trump_card%9]+suits[s.trump]);text($('deck-count'),s.deck+' в колоде');text($('discard'),'Отбой: '+s.discard);
  const name=id=>s.players.find(p=>p.id===id)?.name || 'Игрок';
  let turn=s.finished?(s.winner===null?'Ничья':`Победила команда ${s.winner+1}!`):s.taking?`${name(s.defender)} берёт. Можно подкинуть.`:s.defender===s.you?'Вы защищаетесь':`Защищается ${name(s.defender)}`;
  if(s.series_winner!==null)turn=`Серия завершена! Победила команда ${s.series_winner+1}.`;
  else if(s.consent)turn='Погон подтверждён. Ждём напарника.';
  else if(!s.table.length&&!s.finished)turn=s.attacks.length?'Вашей команде ходить':`Ход команды ${s.players.find(p=>p.id===s.attacker).team+1}`;
  text($('turn'),turn);const actions=$('actions');actions.replaceChildren();
  if(s.can_take)actions.append(button('Беру',()=>action('take')));
  if(s.can_pass)actions.append(button('Больше не подкидываю',()=>action('pass')));
  if(s.pogon)actions.append(button('Поставить погон',()=>action('pogon')));
  if(s.finished&&s.series_winner===null&&s.host===s.you)actions.append(button('Следующая партия',()=>action('next')));
  if(s.pending&&s.host===s.you)actions.append(button('Продолжить ходы компьютеров',()=>action('resume')));
  const hand=$('hand');hand.replaceChildren();
  text($('hand-hint'),Object.keys(s.defenses).length?(target===null?'Сначала выберите карту на столе':'Теперь выберите карту для защиты'):'Подсвечены доступные карты');
  [...s.hand].sort((a,b)=>a-b).forEach(c=>{const attack=s.attacks.includes(c), defend=target!==null&&s.defenses[target]?.includes(c);
    hand.append(card(c,attack?()=>action('attack',{card:c}):defend?()=>action('defend',{card:c,target}):null,attack||defend));});
  if(!s.hand.length)hand.append(el('p',s.finished?'Карты закончились':'Ваши карты закончились. Напарник продолжает игру.','muted'));
  $('events').replaceChildren(...s.events.map(e=>el('p',e)));
}
async function menu(){state=null;target=null;$('menu').hidden=false;$('room').hidden=true;try{const d=await api({op:'list'});$('saved').replaceChildren(...d.rooms.map(r=>button('Вернуться: '+r.code,()=>action('state',{code:r.code}),'quiet')));}catch(e){error(e.message);}}
async function refresh(){const code=state?.code;if(!code)return;try{const d=await api({op:'state',code});if(state?.code===code && (state.revision!==d.revision || state.deal!==d.deal)){state=d;render();}}catch(e){text($('connection'),'Нет связи');error(e.message);}}
$('home').onclick=()=>{if(!busy&&!polling)menu();};
$('start').onclick=()=>action('start');
$('close').onclick=()=>{if(confirm('Закрыть этот стол? Партия и прогресс серии будут потеряны.'))action('close');};
$('copy').onclick=async()=>{try{await navigator.clipboard.writeText(state.code);text($('copy'),'Код скопирован');}catch{error('Код для друзей: '+state.code);}};
document.querySelectorAll('[data-mode]').forEach(b=>b.onclick=()=>action('create',{mode:b.dataset.mode}));
$('join').onsubmit=e=>{e.preventDefault();action('join',{code:$('code').value.trim().toUpperCase()});};
setInterval(async()=>{if(state&&!busy&&!polling&&!document.hidden){polling=true;pollTask=refresh();try{await pollTask;}finally{polling=false;pollTask=null;}}},2500);
menu();
