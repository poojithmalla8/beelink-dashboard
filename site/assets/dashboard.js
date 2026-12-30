const tzOpt={timeZone:'America/Los_Angeles'};
if(typeof Chart!=='undefined'){
  Chart.defaults.color='#8a95ad';Chart.defaults.font.family='Inter';Chart.defaults.borderColor='#232c40';
}
const fmt=n=>n==null||n==='—'?'—':Number(n).toLocaleString('en-US');
function ago(s){s=Math.max(0,Math.round(s));if(s<60)return s+'s ago';if(s<3600)return Math.round(s/60)+' min ago';if(s<86400)return Math.round(s/3600)+' h ago';return Math.round(s/86400)+' d ago'}
const dur=s=>{if(s==null)return'—';const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return d?`${d}d ${h}h`:h?`${h}h ${m}m`:`${m}m`};
const tempColor=t=>t==null?'#8a95ad':t>85?'#ef4444':t>=70?'#f59e0b':'#22c55e';
function fmtB(n){
  if(n==null||Number.isNaN(Number(n)))return '—';
  const u=['B','KB','MB','GB','TB'];
  let i=0,x=Math.max(0,Number(n));
  while(x>=1024 && i<u.length-1){x/=1024;i++;}
  const nstr=i===0?String(Math.round(x)):x>=100?x.toFixed(0):x>=10?x.toFixed(1):x.toFixed(2);
  return nstr+' '+u[i];
}
function fmtBps(bits){
  if(bits==null)return '—';
  const u=['bps','Kbps','Mbps','Gbps'];
  let i=0,x=Math.max(0,Number(bits));
  while(x>=1000 && i<u.length-1){x/=1000;i++;}
  return (x>=10?x.toFixed(1):x.toFixed(2))+' '+u[i];
}
function usd(n){if(n==null||Number.isNaN(n))return '—';return (n<0.01&&n>0?'$'+n.toFixed(4):'$'+n.toFixed(2));}
function setUpdated(d){
  const age=Date.now()/1000-d.generated;
  const udot=document.getElementById('udot'), utxt=document.getElementById('utxt');
  if(udot)udot.className='dot '+(age<1800?'on':'stale');
  if(utxt)utxt.textContent='Updated '+ago(age)+' · '+new Date(d.generated*1000).toLocaleTimeString('en-US',{...tzOpt,hour:'numeric',minute:'2-digit'})+' PT';
}
// stats.json stores history_24h / history_7d in a compact column format
// ({format:'columns', n, cols:{key:[...]}, ifaces:{name:{rx:[...],tx:[...]}}}).
// Expand it back to the list of row objects the pages expect. Old list format passes through.
function expandHistory(h){
  if(!h||Array.isArray(h)||typeof h!=='object'||h.format!=='columns')return h;
  const cols=h.cols||{}, keys=Object.keys(cols), n=Number(h.n)||(cols.t?cols.t.length:0);
  const ifs=h.ifaces&&typeof h.ifaces==='object'?h.ifaces:null, names=ifs?Object.keys(ifs):[];
  const rows=new Array(n);
  for(let i=0;i<n;i++){
    const row={};
    for(const k of keys){const v=cols[k][i];row[k]=v===undefined?null:v;}
    if(ifs){
      const o={};
      for(const name of names){const c=ifs[name]||{};const rx=c.rx?c.rx[i]:null, tx=c.tx?c.tx[i]:null;o[name]={rx:rx===undefined?null:rx,tx:tx===undefined?null:tx};}
      row.ifaces=o;
    }
    rows[i]=row;
  }
  return rows;
}
function expandStats(d){
  if(d&&typeof d==='object'){
    if('history_24h' in d)d.history_24h=expandHistory(d.history_24h);
    if('history_7d' in d)d.history_7d=expandHistory(d.history_7d);
  }
  return d;
}
async function loadStats(){
  const paths=window.STATS_PATHS||['stats.json','../analytics/stats.json'];
  let lastErr;
  for(const p of paths){
    try{
      const r=await fetch(p+'?t='+Date.now(),{cache:'no-store'});
      if(!r.ok)throw new Error('HTTP '+r.status+' for '+p);
      return expandStats(await r.json());
    }catch(e){lastErr=e;}
  }
  throw lastErr||new Error('Could not load stats.json');
}
function bindErr(e){
  const el=document.getElementById('err');
  if(!el)return;
  el.textContent='Could not load stats ('+(e&&e.message?e.message:e)+').';
  el.style.display='block';
}
function clearErr(){const el=document.getElementById('err');if(el)el.style.display='none';}
const charts={};
function draw(id,cfg){if(typeof Chart==='undefined')return;const el=document.getElementById(id);if(!el)return;charts[id]&&charts[id].destroy();charts[id]=new Chart(el,cfg)}
function getRate(){
  const raw=localStorage.getItem('beelink-kwh-rate');
  const n=raw==null?NaN:Number(raw);
  return Number.isFinite(n)&&n>=0?n:0.30;
}
function setRate(v){localStorage.setItem('beelink-kwh-rate',String(v));}
