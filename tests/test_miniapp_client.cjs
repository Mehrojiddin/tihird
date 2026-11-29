// Run with Node 20+: node --test tests/test_miniapp_client.cjs
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

async function client() {
  const nodes = new Map(), requests = [];
  const ctx = vm.createContext({
    window: {Telegram: {WebApp: {initData: 'test', ready(){}, expand(){}}}},
    document: {hidden: false, body: {classList: {add(){}, remove(){}}},
      querySelectorAll: () => [], getElementById(id) {
        if(!nodes.has(id)) nodes.set(id, {textContent:'', hidden:false, replaceChildren(){}});
        return nodes.get(id);
      }},
    AbortSignal: {timeout: () => undefined}, setInterval(){},
    fetch: async (url, options) => {
      const body = JSON.parse(options.body); requests.push(body);
      return {ok:true,json:async()=>body.op==='list'?{rooms:[]}:JSON.parse(vm.runInContext('JSON.stringify(state)',ctx))};
    },
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../static/miniapp.js'),'utf8'),ctx);
  await new Promise(resolve=>setImmediate(resolve));
  vm.runInContext("state={code:'ABC',revision:1,deal:'deal1',stamp:'t1.0.0'}; var renders=0; render=()=>{renders++}",ctx);
  return {ctx,requests};
}

test('click during poll waits and sends once, with original deal and stamp',async()=>{
  const {ctx,requests}=await client();let release;
  ctx.held=new Promise(resolve=>release=resolve);
  vm.runInContext('polling=true;pollTask=held',ctx);
  const pending=vm.runInContext("action('attack',{card:8})",ctx);
  await vm.runInContext("action('attack',{card:8})",ctx);
  assert.equal(requests.filter(r=>r.op==='attack').length,0);
  vm.runInContext("state={...state,deal:'deal2',stamp:'t2.0.0'}",ctx);
  release();await pending;
  const attacks=requests.filter(r=>r.op==='attack');
  assert.equal(attacks.length,1);
  assert.equal(attacks[0].deal,'deal1');assert.equal(attacks[0].stamp,'t1.0.0');
  assert.equal(vm.runInContext('busy',ctx),false);
});

test('unchanged polls preserve card elements and selection',async()=>{
  const {ctx}=await client();
  await vm.runInContext('refresh()',ctx);
  assert.equal(vm.runInContext('renders',ctx),0);
});
