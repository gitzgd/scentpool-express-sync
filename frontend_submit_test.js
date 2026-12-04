/* Ordinary shipment entry must never wait for or refetch recent shipments. */
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const source = fs.readFileSync('static/app.js', 'utf8');
function functionSource(name) {
  const start = source.search(new RegExp(`(?:async )?function ${name}\\(`));
  const end = source.indexOf('\nfunction ', start + 1);
  const asyncEnd = source.indexOf('\nasync function ', start + 1);
  return source.slice(start, Math.min(...[end, asyncEnd].filter(n => n >= 0)));
}
const nodes = new Map(), requests = [];
function node(id, dataset={}) {
  const n = {innerHTML:'', dataset, handlers:{}, addEventListener(k, fn){this.handlers[k]=fn;}};
  nodes.set(id,n); return n;
}
const category=node('category',{itemCategory:'0'}), product=node('product',{itemProduct:'0'}),
  qty=node('quantity',{itemQuantity:'0'}), remove=node('remove',{removeItem:'0'}),
  aside=node('aside'), box=node('itemsBox'), add=node('addItemBtn'), form=node('shipmentForm'),
  recent=node('submitRecent'), retry=node('retrySubmitRecent');
const selectors={'[data-item-category]':[category],'[data-item-product]':[product],
  '[data-item-quantity]':[qty],'[data-remove-item]':[remove]};
let valid=true, captures=0;
const c=vm.createContext({console, state:{submitItems:[{category:'旧类',barcode:'OLD',quantity:2}]},
  document:{querySelectorAll:s=>selectors[s]||[], querySelector:s=>s==='aside.panel'?aside:product,
    getElementById:id=>nodes.get(id)},
  captureSubmitDraft:()=>captures++, render:()=>{throw Error('whole-page render during local edit');},
  productOptions:(cat,code)=>`${cat}:${code}`, renderSubmitSummary:()=>JSON.stringify(c.state.submitItems),
  renderSubmitItemRows:()=>JSON.stringify(c.state.submitItems), renderMiniShipments:s=>`rows:${s.length}`,
  bindTrackingDetails:()=>{}, StaleViewError:class extends Error{},
  api:url=>new Promise((resolve,reject)=>requests.push({url,resolve,reject}))});
for(const name of ['loadSubmitRecent','updateSubmitSummary','updateSubmitItems','bindSubmitItems','bindSubmit']) vm.runInContext(functionSource(name),c);
const check=()=>{if(!valid) throw new c.StaleViewError();};
(async()=>{
  const loading=c.loadSubmitRecent(check);
  c.bindSubmit();
  category.value='线香'; category.handlers.change({currentTarget:category});
  assert.equal(product.innerHTML,'线香:'); assert.equal(c.state.submitItems[0].barcode,'');
  product.value='NEW'; product.handlers.change({currentTarget:product});
  assert.match(aside.innerHTML,/NEW/);
  qty.value='4'; qty.handlers.input({currentTarget:qty}); assert.equal(c.state.submitItems[0].quantity,4);
  add.handlers.click(); assert.equal(c.state.submitItems.length,2);
  remove.handlers.click({currentTarget:remove}); assert.equal(c.state.submitItems.length,1);
  remove.handlers.click({currentTarget:remove}); assert.equal(c.state.submitItems.length,1,'keep empty item row');
  assert.equal(requests.length,1,'local controls do not fetch');
  assert.equal(requests[0].url,'/api/shipments?page=1&page_size=6');
  assert(captures>=5); assert.match(recent.innerHTML,/正在读取/);
  requests[0].reject(Error('offline')); await loading;
  assert.match(recent.innerHTML,/读取失败/); assert.doesNotMatch(recent.innerHTML,/暂无记录/);
  const second=retry.handlers.click(); requests[1].resolve({shipments:[]}); await second;
  assert.match(recent.innerHTML,/rows:0/);
  const late=c.loadSubmitRecent(check); const before=recent.innerHTML;valid=false;
  requests[2].resolve({shipments:[{}]}); await late;assert.equal(recent.innerHTML,before,'stale view cannot write');
  valid=true; const failed=c.loadSubmitRecent(check);valid=false;requests[3].reject(Error('late'));
  await failed;assert.doesNotMatch(recent.innerHTML,/读取失败/,'stale failure cannot write');
  const entry=functionSource('renderSubmit');
  assert.doesNotMatch(entry,/await (?:api|loadSubmitRecent)/,'entry cannot await recent records');
  assert.match(entry,/void loadSubmitRecent\(currentView\)/);
  console.log('ordinary shipment entry: immediate controls, bounded recent read, errors/retry/stale results passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
