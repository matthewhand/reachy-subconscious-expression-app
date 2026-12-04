/* Pane workspace (issue #68). Real data: /state, /transcript, /events, the
   existing control endpoints, /camera/stream[.mjpg]. Layout engine and
   visuals adapted from the approved concept 4. */
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function ic(n,c){return '<svg class="ic '+(c||'')+'" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'+(ICONS[n]||'')+'</svg>';}
var Q=new URLSearchParams(location.search);
function lsGet(k){try{return localStorage.getItem(k);}catch(e){return null;}}
function lsSet(k,v){try{localStorage.setItem(k,v);}catch(e){}}
(function(){var q=Q.get('theme')||lsGet('reachy.ws.theme');document.documentElement.setAttribute('data-theme',(q==='light'||q==='dark')?q:'dark');})();

var PANES={
 talk:{t:'Conversation',s:'Talk',i:'message-square',d:'What Reachy heard and said'},
 state:{t:'Inspector',s:'State',i:'gauge',d:'Live mode, motors, wake word, volume'},
 score:{t:'Score',s:'Score',i:'audio-lines',d:'Moves, sense and say timeline'},
 cam:{t:'Camera',s:'Camera',i:'camera',d:'Live view (starts only when you ask)'},
 ctl:{t:'Controls',s:'Controls',i:'sliders-horizontal',d:'The /glance controls: mode, toggles, head'},
 face:{t:'Ambient face',s:'Face',i:'smile',d:'The orb: state at a glance'},
 lab:{t:'Lab',s:'Lab',i:'flask-conical',d:'Experimental tools (preview)'},
 voice:{t:'Voice Profiles',s:'Voice',i:'mic',d:'Pipeline & model selection per mode/wake'}
};
var ORDER=['talk','state','score','cam','ctl','face','lab','voice'];
var CLS_NAME={ultrawide:'Ultrawide',desktop:'Desktop','laptop':'Laptop','tablet-landscape':'Tablet ↔','tablet-portrait':'Tablet ↕',phone:'Phone'};
var CLS_VP={ultrawide:'≥ 2200 px',desktop:'1500–2199 px',laptop:'1100–1499 px','tablet-landscape':'700–1099 px, wide','tablet-portrait':'700–1099 px, tall',phone:'< 700 px'};
var PRESET_NAMES={focus:'Focus',talk:'Talk',operator:'Operator',everything:'Everything',custom:'Custom'};  /* 'custom' = panes picked by hand on a tablet; not a menu preset */
var PRESET_KEYS=['focus','talk','operator','everything'];

/* ---- layout trees ---- */
function R(){return {d:'row',k:[].slice.call(arguments)};}
function C(){return {d:'col',k:[].slice.call(arguments)};}
var TREES={
 desktop:{
  everything:C([3.4,R([1.2,'talk'],[.95,C([1,'face'],[1.1,'cam'])],[.95,'ctl'],[.85,C([1.35,'state'],[1,'lab'])])],[1.15,'score']),
  operator:C([3.3,R([2.2,'cam'],[1.1,'ctl'],[.9,'state'])],[1.1,'score']),
  talk:C([3.3,R([1.6,'talk'],[1,C([1.2,'face'],[1,'state'])])],[1.1,'score']),
  focus:C([6,'talk'],[1,'score'])},
 ultrawide:{
  everything:R([1.15,C([2.2,'talk'],[1,'score'])],[1.9,C([1,R([1,'face'],[1,'cam'])],[1.35,R([1,'state'],[1.1,'ctl'],[.9,'lab'])])])},
 laptop:{
  everything:C([1,R([1.45,'talk'],[1,C([1.3,'state'],[1,'cam'])])],['224px','score']),
  operator:C([1,R([1.5,'cam'],[1,'ctl'],[.9,'state'])],['224px','score']),
  talk:C([1,R([1.5,'talk'],[1,'face'])],['224px','score']),
  focus:C([1,'talk'],['64px','score'])},
 'tablet-landscape':{
  operator:C([1,R([1,'ctl'],[1,'cam'])],['232px','score']),
  talk:C([1,R([1,'talk'],[1,'face'])],['232px','score']),
  focus:C([1,'talk'],['60px','score'])}
};
TREES.ultrawide.operator=TREES.desktop.operator;TREES.ultrawide.talk=TREES.desktop.talk;TREES.ultrawide.focus=TREES.desktop.focus;
var PRESET_DESC={
 desktop:{focus:'One pane, Score as a thin strip',talk:'Conversation + Face + Inspector',operator:'Camera + Controls + Inspector (like /glance)',everything:'All 7 panes tiled'},
 ultrawide:{focus:'One pane, Score as a thin strip',talk:'Conversation + Face + Inspector',operator:'Camera + Controls + Inspector (like /glance)',everything:'All 7 panes, Score under Talk'},
 laptop:{focus:'One pane, Score as a thin strip',talk:'Conversation + Face',operator:'Camera + Controls + Inspector',everything:'3 tiled panes + Score strip'},
 'tablet-landscape':{focus:'One pane, Score collapsed',talk:'Conversation + Face',operator:'Controls + Camera',everything:'Needs a wider screen'},
 'tablet-portrait':{focus:'Primary pane, Score collapsed',talk:'Primary pane + Score dock',operator:'Primary pane + Score dock',everything:'Needs a wider screen'},
 phone:{focus:'One pane at a time',talk:'One pane at a time',operator:'One pane at a time',everything:'Needs a wider screen'}
};
/* Preset -> which pane a one-pane class (tablet portrait / phone) opens. */
var ONE_PANE={focus:'talk',talk:'talk',operator:'ctl',everything:'state'};

function detectCls(w,h){w=w==null?innerWidth:w;h=h==null?innerHeight:h;if(w>=2200)return 'ultrawide';if(w>=1500)return 'desktop';if(w>=1100)return 'laptop';if(w>=700)return w>h?'tablet-landscape':'tablet-portrait';return 'phone';}
var FORCED=Q.get('layout');
var CLS=FORCED||detectCls();
if(CLS==='tablet'||CLS==='tabletp')CLS='tablet-portrait';if(CLS==='tabletl')CLS='tablet-landscape';
function list(k){var v=Q.get(k);return v?v.split(',').filter(Boolean):[];}

/* ---- remembered layout, one record per device class ---- */
var S={preset:'everything',closed:[],min:[],max:null,menu:null,tab:'talk',more:null,p1:'talk',p2:'state',dock:'open',slots:null,sizes:{},perm:{}};
function lsKey(c){return 'reachy.ws.v1.'+(c||CLS);}
var PERSIST=['preset','closed','min','tab','p1','p2','dock','slots','sizes','perm'];
function loadLayout(){
 var d={preset:'everything',closed:[],min:[],max:null,menu:null,tab:'talk',more:null,p1:'talk',p2:'state',dock:'open',slots:null,sizes:{},perm:{}};
 try{var sv=JSON.parse(lsGet(lsKey())||'null');if(sv&&typeof sv==='object')PERSIST.forEach(function(k){if(sv[k]!=null)d[k]=sv[k];});}catch(e){}
 if(!PRESET_NAMES[d.preset])d.preset='everything';
 ['closed','min'].forEach(function(k){if(!Array.isArray(d[k]))d[k]=[];d[k]=d[k].filter(function(x){return PANES[x];});});
 [['p1','talk'],['p2','state']].forEach(function(a){if(!PANES[d[a[0]]])d[a[0]]=a[1];});
 if(d.tab!=='more'&&!PANES[d.tab])d.tab='talk';
 if(!d.sizes||typeof d.sizes!=='object')d.sizes={};if(!d.perm||typeof d.perm!=='object')d.perm={};
 if(!lsGet(lsKey())&&CLS==='tablet-portrait')d.preset='talk';
 if(!lsGet(lsKey())&&CLS==='tablet-landscape')d.preset='custom';  /* Conversation + Inspector, picked by hand */
 if(d.preset==='everything'&&CLS==='tablet-landscape')d.preset='custom';
 if(d.preset==='everything'&&CLS==='tablet-portrait')d.preset='talk';
 if(Q.get('preset')&&PRESET_NAMES[Q.get('preset')])d.preset=Q.get('preset');
 if(Q.get('closed'))d.closed=list('closed');if(Q.get('min'))d.min=list('min');
 if(Q.get('tab'))d.tab=Q.get('tab')==='controls'?'ctl':Q.get('tab');
 if(Q.get('p1'))d.p1=Q.get('p1');if(Q.get('p2'))d.p2=Q.get('p2');
 if(Q.get('dock'))d.dock=Q.get('dock');if(Q.get('max'))d.max=Q.get('max');if(Q.get('more'))d.more=Q.get('more');
 S=d;
}
function saveLayout(){var o={};PERSIST.forEach(function(k){o[k]=S[k];});lsSet(lsKey(),JSON.stringify(o));}
loadLayout();
function savePreset(){saveLayout();}

function treeFor(){var T=TREES[CLS]||TREES.desktop;return T[S.preset]||T.everything||TREES.desktop.everything;}
function leaves(n,o){o=o||[];if(typeof n==='string')o.push(n);else n.k.forEach(function(c){leaves(c[1],o);});return o;}
function prune(n,hide){if(typeof n==='string')return hide.indexOf(n)>=0?null:n;
  var k=[];n.k.forEach(function(c){var r=prune(c[1],hide);if(r)k.push([c[0],r]);});
  if(!k.length)return null;if(k.length===1)return k[0][1];return {d:n.d,k:k};}
function relabel(n){if(typeof n==='string')return (n!=='score'&&S.perm[S.preset+'|'+n])||n;return {d:n.d,k:n.k.map(function(c){return [c[0],relabel(c[1])];})};}
function sizeStyle(f){if(typeof f==='string')return 'flex:0 0 '+f;return 'flex:'+f+' 1 0';}
function esl(n){return n==null?'':n;}

/* ---- live data cache ---- */
var D={state:null,transcript:[],events:[],lanes:{moves:true,sense:true,say:true,tools:false},evVer:0,
 vol:null,listening:null,chatOn:null,cam:null,dash:null,sfx:null,obj:null,wake:null,auth:true,net:true,offset:0,
 firstOk:false,seen:{},changed:{},busy:{},toast:null,camOn:false,camErr:null,camDashOpen:false,
 voiceOptions:null,voiceProfiles:null,voiceLevel:'default',voiceIdentifier:null};
function nowS(){return Date.now()/1000+D.offset;}
function api(path,opts){
 var u=new URL(path,location.origin);var t=Q.get('token');if(t&&!u.searchParams.has('token'))u.searchParams.set('token',t);
 return fetch(u.toString(),Object.assign({credentials:'same-origin'},opts||{}));
}
function jget(path){return api(path).then(function(r){
 if(r.status===401||r.status===403){D.auth=false;throw new Error('auth');}
 if(!r.ok)throw new Error(String(r.status));D.auth=true;return r.json();});}
function formBody(o){var p=new URLSearchParams();Object.keys(o).forEach(function(k){p.set(k,String(o[k]));});return p.toString();}

/* ---- derived state ---- */
function G(){return (D.state&&D.state.guardian)||{};}
function motorsShort(){var t=motorsText();return t==='—'?'':(t==='E-stopped'?'e-stopped':(t.toLowerCase().indexOf('off')===0?'off':'on'));}
function motorsText(){var g=G(),sub=(D.state&&D.state.subconscious)||{};
 if(g.motor_estop)return 'E-stopped';
 if(!D.state)return '—';
 return sub.motors_at_rest===true?'Off (at rest)':(sub.motors_at_rest===false?'On':'—');}
function modeInfo(){var g=G();
 if(!D.state||g.online===false)return {k:'offline',l:'Offline',face:'Offline',dot:'err'};
 if(g.motor_estop)return {k:'estop',l:'E-stopped',face:'E-stopped',dot:'err'};
 if(g.guard_mode_engaged)return {k:'guard',l:'Guard',face:'Guarding',dot:'ok'};
 var s=String(g.state||'').toUpperCase();
 if(s==='SLEEPING')return {k:'sleep',l:g.sleep_locked?'Sleep · locked':'Sleep',face:'Sleeping',dot:'warn'};
 if(s==='LISTENING'||s==='THINKING'||s==='SPEAKING')return {k:'chat',l:'Chat',face:s==='SPEAKING'?'Speaking':(s==='THINKING'?'Thinking':'Listening'),dot:'ok'};
 if(s==='MUTED')return {k:'muted',l:'Muted',face:'Muted',dot:'warn'};
 if(s==='IDLE'){
  var rest=((D.state.subconscious)||{}).motors_at_rest===true;
  return rest?{k:'rest',l:'Rest',face:'Rest',dot:'warn'}:{k:'statue',l:'Statue',face:'Statue',dot:'ok'};}
 return {k:'unknown',l:'Unknown',face:'Unknown',dot:'warn'};}
function wakeText(){var g=G();
 if(!D.state)return '—';
 if(g.wake_word_armed===false)return 'not armed';
 var w=(D.wake&&D.wake.default)||'';return (w?w.replace(/_/g,' '):'armed');}
function ago(ts){if(!ts)return '';var d=Math.max(0,Math.round(nowS()-ts));if(d<5)return 'just now';if(d<90)return d+' s ago';if(d<5400)return Math.round(d/60)+' min ago';return Math.round(d/3600)+' h ago';}

/* ---- score model from /events ---- */
function buildScore(){
 var now=nowS();var sc={moves:[],sense:[],say:[],tool:[]};var rowEnd=[-1e9,-1e9,-1e9];
 (D.events||[]).forEach(function(e){var t=e.ts-now;if(t<-60||t>60)return;var lab=String(e.label||'');
  if(e.lane==='moves'){var d=e.dur||4;sc.moves.push({t:t,d:d,l:lab,s:lab.slice(0,8)});}
  else if(e.lane==='say'){var d2=Math.max(3,e.dur||4);sc.say.push({t:t,d:d2,l:lab,s:lab.slice(0,14)});}
  else if(e.lane==='sense'){var k=e.kind==='voice'?'voice':(e.kind==='noise'?'noise':(e.kind==='wake'?'wake':'state'));
   var d3=(k==='voice'||k==='noise')?Math.max(2,e.dur||3):0;var iconN=k==='wake'?'ear':(k==='state'?'clock':'radio');
   var span=t+(d3||(26+lab.length*5.8)/16);var row=0;for(row=0;row<3;row++){if(rowEnd[row]<=t)break;}if(row>2)row=t%2>1?1:2;rowEnd[row]=span;
   sc.sense.push({t:t,d:d3,k:k,l:lab,row:row,i:iconN});}
 });
 return sc;}
var SCORE=buildScore();
function nowNext(){
 var now=nowS();var last=null;(D.events||[]).forEach(function(e){if(e.ts<=now&&(e.lane==='moves'||e.lane==='say'||e.lane==='sense'))last=e;});
 var mi=modeInfo();
 return {now:mi.l+(last?' · '+last.label:''),next:'— (no queue feed yet · preview)',last:last};}

function _st(t,d){return (t+d<=0)?'past':(t<=0?'now':'next');}
function _x(t){return 'left:calc(var(--pps)*'+(t+60)+')';}
function _bars(n,seed,pn){var o='';var r=seed;for(var i=0;i<n;i++){r=(r*9301+49297)%233280;var h=22+Math.round(r/233280*70);var u=(pn!=null&&i>=pn)?' class="u"':'';o+='<s'+u+' style="height:'+h+'%"></s>';}return o;}
function renderScore(el,o){
  var pps=o.pps;var h='';var nn=nowNext();
  if(o.head==='inline'){
    h+='<div class="score-head notitle"><div class="ttl"></div><div class="sum"><b>Now</b> '+esc(nn.now)+'</div>';
    if(!o.noLegend)h+='<div class="legend"><span><i class="p"></i>past</span><span><i class="n"></i>now</span></div>';
    h+='<button class="btn follow" type="button">'+ic('crosshair','s')+'<span>Follow now</span></button></div>';}
  h+='<div class="score-scroll"><div class="score-track"><div class="zone-past"></div><div class="ruler"><span class="corner"></span>';
  for(var t=-60;t<=60;t+=5){var big=(t%10===0);var lab=t===0?'':(t<0?'−'+(-t)+'s':'+'+t+'s');h+='<span class="tk'+(big?'':' m')+'" style="'+_x(t)+'">'+(big?lab:'')+'</span>';}
  h+='</div><div class="lane moves"><div class="lane-label">'+ic('person-standing')+'<span>MOVES</span></div>';
  SCORE.moves.forEach(function(m){var s=_st(m.t,m.d);var p=s==='now'?'<span class="prog" style="width:'+Math.round(-m.t/m.d*100)+'%"></span>':'';
    var wpx=m.d*pps-2;var lab=(m.l.length*6.5+18<=wpx)?m.l:(m.s||m.l);var showd=(lab.length*6.5+46<=wpx);
    h+='<div class="it mv '+s+'" style="'+_x(m.t)+';width:calc(var(--pps)*'+m.d+' - 2px)">'+p+'<span>'+esc(lab)+'</span>'+(showd?'<small>'+m.d+'s</small>':'')+'</div>';});
  h+='</div><div class="lane sense"><div class="lane-label">'+ic('radio')+'<span>SENSE</span></div>';
  SCORE.sense.forEach(function(s){var st=_st(s.t,s.d||0.01);var top='top:calc(4px + '+s.row+'*var(--row))';
    if(s.k==='noise'||s.k==='voice'){var n=Math.max(2,Math.round(s.d*pps/5));var bl='';var r=s.k==='noise'?7:3;for(var i=0;i<n;i++){r=(r*9301+49297)%233280;var hh=(s.k==='noise')?(3+Math.round(r/233280*12)):(4+Math.round(Math.abs(Math.sin(i/2.1))*10));bl+='<s style="height:'+hh+'px"></s>';}
      h+='<div class="it sn '+st+'" style="'+_x(s.t)+';'+top+'"><span class="blips">'+bl+'</span><span class="lb">'+esc(s.l)+'</span></div>';}
    else h+='<div class="it sn '+st+'" style="'+_x(s.t)+';'+top+'"><span class="nd '+(s.k==='wake'?'dia':'')+'">'+ic(s.i)+'</span><span class="lb">'+esc(s.l)+'</span></div>';});
  h+='</div><div class="lane say"><div class="lane-label">'+ic('volume-2')+'<span>SAY</span></div>';
  SCORE.say.forEach(function(s,k){var st=_st(s.t,s.d);var n=Math.max(6,Math.round(s.d*pps/3.5));var pn=st==='now'?Math.round(n*(-s.t/s.d)):null;
    var sw=s.d*pps-2;var sl=(s.l.length*6.2+16<=sw)?s.l:(s.s||s.l);h+='<div class="it sy '+st+'" style="'+_x(s.t)+';width:calc(var(--pps)*'+s.d+' - 2px)"><span class="tx">'+esc(sl)+'</span><span class="wv">'+_bars(n,17+k*31,pn)+'</span></div>';});
  h+='</div><div class="lane tl"><div class="lane-label">'+ic('wrench')+'<span>TOOLS</span><span class="pvw" title="No tool-call feed exists yet; nothing is shown here">preview</span></div></div><div class="playhead"><b>NOW</b></div></div></div>';
  el.innerHTML=h;
  var sc=el.querySelector('.score-scroll');
  function spans(){var o2=[];var cw=el.classList.contains('xl')?6.4:5.8;
    SCORE.moves.forEach(function(m){o2.push([m.t,m.t+m.d]);});
    SCORE.say.forEach(function(m){o2.push([m.t,m.t+m.d]);});
    SCORE.sense.forEach(function(s){var px=(s.k==='noise'||s.k==='voice')?(s.d*pps+8+s.l.length*cw):(26+s.l.length*cw);o2.push([s.t,s.t+px/pps]);});
    return o2;}
  function follow(){var lbl=parseFloat(el.style.getPropertyValue('--lbl'))||60;var avail=sc.clientWidth-lbl;var span=avail/pps;var na=o.nowAt||0.42;
    var ideal=-na*span;var best=null,bc=1e9;var sp=spans();
    for(var tl=ideal-12;tl<=ideal+12;tl+=0.25){var tr=tl+span;if(tl<-60||tr>60)continue;if(tl+1.2>0||tr-1.2<0)continue;
      var bad=0;sp.forEach(function(q){if((q[0]<tl-0.01&&q[1]>tl+0.01)||(q[0]<tr&&q[1]>tr))bad++;});
      var cost=bad*100+Math.abs(tl-ideal);if(cost<bc){bc=cost;best=tl;}}
    if(best===null)best=ideal;sc.scrollLeft=(best+60)*pps-lbl;
    var wl=sc.scrollLeft+lbl,wr=sc.scrollLeft+sc.clientWidth;sc.querySelectorAll('.tk').forEach(function(k){if(!k.textContent)return;var x=k.offsetLeft,w=k.scrollWidth;k.style.color=(x<wl||x+w+4>wr)?'transparent':'';});}
  var keep=o.keepScroll;
  if(keep!=null&&o.following===false){sc.scrollLeft=keep;}else{follow();}
  el._follow=follow;
  var mine=el.querySelector('.follow');if(mine)mine.addEventListener('click',function(){o.host&&(o.host._following=true);follow();});
  sc.addEventListener('wheel',function(){if(o.host)o.host._following=false;},{passive:true});
  sc.addEventListener('touchmove',function(){if(o.host)o.host._following=false;},{passive:true});
}
function fitScore(pb,force){
  var host=pb.querySelector('.score-host');if(!host)return;
  var W=pb.clientWidth,H=pb.clientHeight;if(!W||!H)return;
  var key=W+'x'+H+'v'+D.evVer;if(host._key===key&&!force)return;host._key=key;
  var inline=host.dataset.head==='inline';
  var avail=H-(inline?30:0)-20;
  var mins=[30,52,38,40];
  if(avail<mins[0]+mins[1]+mins[2]+mins[3]){renderMini(host,W);return;}
  var w=[.2,.29,.255,.255];var extra=avail-(mins[0]+mins[1]+mins[2]+mins[3]);var L=w.map(function(x,i){return mins[i]+Math.floor(extra*x);});
  L[1]+=avail-(L[0]+L[1]+L[2]+L[3]);
  var pps=W<460?12:(W<800?16:(W<1500?21:26));var lbl=W<460?46:(W<700?54:62);
  var prevSc=host.querySelector('.score-scroll');var keepL=prevSc?prevSc.scrollLeft:null;
  var sc=document.createElement('div');sc.className='score'+(L[1]>=64&&W>=1100?' xl':'');
  var rowH=Math.max(15,Math.min(24,Math.floor((L[1]-6)/3)));
  var chh=Math.max(16,Math.min(24,Math.floor((L[3]-9)/2)));
  var mh=Math.max(20,Math.min(34,L[0]-8));
  var st=sc.style;st.setProperty('--pps',pps+'px');st.setProperty('--lbl',lbl+'px');st.setProperty('--h-moves',L[0]+'px');st.setProperty('--h-sense',L[1]+'px');st.setProperty('--h-say',L[2]+'px');st.setProperty('--h-tool',L[3]+'px');
  st.setProperty('--row',rowH+'px');st.setProperty('--chh',chh+'px');st.setProperty('--mh',mh+'px');
  host.innerHTML='';host.appendChild(sc);
  if(host._following==null)host._following=true;
  renderScore(sc,{pps:pps,head:inline?'inline':'none',noLegend:W<700,nowAt:W<460?.72:.8,host:host,keepScroll:keepL,following:host._following});
  if(W<460)sc.querySelectorAll('.lane-label').forEach(function(e){e.style.fontSize='8.5px';e.style.letterSpacing='.03em';});
  host._follow=function(){host._following=true;sc._follow();};
}
function renderMini(host,W){
  var nn=nowNext();var ev=(D.events||[]).filter(function(e){return e.ts<=nowS();}).slice(-5).reverse();
  var h='<div class="score-mini"><span class="tag">NOW</span><span class="qchip lane-sense now">'+ic('radio')+esc(modeInfo().l)+'</span>';
  ev.forEach(function(o){var c=o.lane==='moves'?'moves':(o.lane==='say'?'say':'sense');var i=o.lane==='moves'?'person-standing':(o.lane==='say'?'volume-2':'radio');h+='<span class="qchip lane-'+c+' next">'+ic(i)+esc(o.label)+' <small>'+ago(o.ts)+'</small></span>';});
  h+='</div>';host.innerHTML=h;
  var m=host.firstChild;var kids=[].slice.call(m.children);
  while(m.scrollWidth>m.clientWidth&&kids.length>3){var k=kids.pop();m.removeChild(k);}
  host._follow=function(){};
}

/* ---- pane bodies (live) ---- */
function chatItems(){
 var items=[];
 (D.transcript||[]).forEach(function(r){if(typeof r.ts==='number')items.push({ts:r.ts,t:'tr',r:r});});
 (D.events||[]).forEach(function(e){if(e.lane==='sense'&&(e.kind==='wake'||e.kind==='state'))items.push({ts:e.ts,t:e.kind,e:e});});
 items.sort(function(a,b){return a.ts-b.ts;});
 return items.slice(-40);
}
function chatHTML(){
 var items=chatItems();
 if(!items.length)return '<div class="emptyhint">'+ic('ear','s')+'<b>Nothing heard yet</b><span>Say a wake word, then talk. What Reachy heard and said appears here — read-only.</span></div>';
 var h='';
 items.forEach(function(it){
  if(it.t==='wake'){h+='<div class="evt"><span class="tag">'+ic('ear','s')+'Wake word · '+esc(String(it.e.label).replace(/_/g,' '))+'</span><span class="when">'+esc(ago(it.ts))+'</span></div>';}
  else if(it.t==='state'){h+='<div class="sys"><span>'+ic('power','s')+esc(it.e.label)+' · '+esc(ago(it.ts))+'</span></div>';}
  else{var r=it.r;
   if(r.role==='assistant'||(r.role!=='user'&&!r.text&&r.announce_text)){var tx=r.text||r.announce_text;
    h+='<div class="msg r"><span class="av"></span><div><div class="bub">'+esc(tx)+'</div><div class="meta">'+esc(ago(r.ts))+'</div></div></div>';}
   else{
    if(r.text)h+='<div class="msg u"><div><div class="bub">'+esc(r.text)+'</div><div class="meta">'+esc(ago(r.ts))+'</div></div></div>';
    if(r.intent||(r.primitives&&r.primitives.length)){h+='<div class="evt"><span class="tag mode">'+ic('sparkles','s')+esc(r.intent||'expression')+'</span>'+(r.primitives&&r.primitives.length?'<span style="opacity:.5">→</span><span class="tag">'+esc(r.primitives.slice(0,3).join(', '))+'</span>':'')+'</div>';}
    if(r.announce_text&&r.role==='user')h+='<div class="msg r"><span class="av"></span><div><div class="bub">'+esc(r.announce_text)+'</div></div></div>';
   }}
 });
 return h;
}
function bodyTalk(){
 return '<div class="chat-scroll" data-live="talk"><div class="chat-col">'+chatHTML()+'</div></div>'+
 '<div class="composer"><div class="in"><button class="mic" aria-label="Talk" disabled title="Voice-first: talk to Reachy out loud. Typing here is a preview.">'+ic('mic')+'</button><div class="field">'+ic('command','s')+'<span>Say it out loud<span class="opt2"> — typing here is a preview</span></span></div><button class="btn icon sendb" aria-label="Send" disabled>'+ic('send','s')+'</button></div>'+
 '<div class="sugg tryline"><span>Try saying:</span><em>“okay nabu, what can you do?”</em><em>“go to sleep”</em><em>“set volume to 60”</em></div></div>';
}
function tile(key,label,valueHtml,valueText,o){
 o=o||{};var prev=D.seen[key];var cls='tile'+(o.wide?' wide':'')+(o.cls?' '+o.cls:'');
 if(prev!==undefined&&prev!==valueText)D.changed[key]=Date.now();D.seen[key]=valueText;
 var ch=D.changed[key]&&Date.now()-D.changed[key]<20000;if(ch)cls+=' changed';
 return '<div class="'+cls+'"><div class="k"><span>'+esc(label)+'</span>'+(ch?'<span class="badge">just changed</span>':(o.badge?'<span class="badge pend">'+esc(o.badge)+'</span>':''))+'</div><div class="v">'+valueHtml+'</div>'+(o.sub?'<div class="sub">'+esc(o.sub)+'</div>':'')+'</div>';
}
var roverExpiry=null;
function roverStatusLost(){
 if(D.state&&D.state.rover_charge){
  D.state.rover_charge={state:'unavailable',locked:true,message:'Cable status unavailable · Motion locked'};
 }
}
function stateHTML(){
 if(!D.state)return '<div class="emptyhint">'+ic('radio','s')+'<b>'+(D.auth?'Waiting for the robot':'Sign-in needed')+'</b><span>'+(D.auth?'No state yet.':'Open this page with your access token.')+'</span></div>';
 var g=G(),mi=modeInfo(),a=D.state.audio||{};
 var trail=(D.events||[]).filter(function(e){return e.kind==='state';}).slice(-4);
 var h='';
 h+='<div class="tile wide'+(D.changed.mode&&Date.now()-D.changed.mode<20000?' changed':'')+'"><div class="k"><span>Mode</span>'+(D.changed.mode&&Date.now()-D.changed.mode<20000?'<span class="badge">just changed</span>':'')+'</div><div class="v">'+ic(mi.k==='sleep'?'moon':(mi.k==='guard'?'shield':'message-square'),'s')+esc(mi.l)+(trail.length?' <small>'+esc(trail[trail.length-1].label)+' · '+esc(ago(trail[trail.length-1].ts))+'</small>':'')+'</div>'+
  (trail.length>1?'<div class="trail t-trail">'+trail.map(function(e,i){return (i?ic('chevron-right'):'')+'<span'+(i===trail.length-1?' class="cur"':'')+'>'+esc(String(e.label).split(' → ').pop())+'</span>';}).join('')+'</div>':'')+'</div>';
 if(D.seen.mode!==undefined&&D.seen.mode!==mi.l)D.changed.mode=Date.now();D.seen.mode=mi.l;
 var rover=D.state.rover_charge;
 if(rover)h+=tile('rover-charge','Rover charging interlock',esc(rover.message),rover.state,{wide:true});
 h+=tile('motors','Motors','<span class="'+(g.motor_estop?'bad':'ok')+'">●</span>'+esc(motorsText()),motorsText());
 h+=tile('lock','Sleep lock',ic(g.sleep_locked?'lock':'lock-open','s')+(g.sleep_locked?'On':'Off'),String(!!g.sleep_locked));
 h+=tile('wake','Wake word','<span class="'+(g.wake_word_armed===false||g.sleep_locked?'bad':'ok')+'">●</span>'+esc(wakeText()),wakeText()+g.sleep_locked,{sub:g.sleep_locked?'ignored while locked':null});
 h+=tile('listen','Listening',ic('ear','s')+(D.listening==null?'—':(D.listening?'On':'Off')),String(D.listening));
 var vp=D.vol;h+=tile('vol','Volume',vp==null?'—':esc(vp)+'%',String(vp),{sub:null});
 var voice=(D.state.current_persona&&D.state.current_persona.name)||'—';
 h+=tile('voice','Voice',esc(voice),voice+'|'+(D.state.current_voice_engine||''),{sub:D.state.current_voice_engine?String(D.state.current_voice_engine):null});
 h+=tile('chat','Chat allowed',D.chatOn==null?'—':(D.chatOn?'Yes':'No'),String(D.chatOn));
 var amb=D.state.ambient_noise;var ambt=amb&&amb.classification?amb.classification:'—';
 h+=tile('noise','Noise',esc(ambt),ambt);
 var up=g.updated_at?ago(g.updated_at):'';
 h+='<div class="tile wide t-link"><div class="k"><span>Link</span></div><div class="v"><span class="'+(g.online===false||!D.net?'bad':'ok')+'">●</span>'+(g.online===false?'Guardian offline':'Guardian online')+(up?' <small>· heartbeat '+esc(up)+'</small>':'')+'</div></div>';
 return h;
}
var ROVER_COSTUME_KEY='reachy.ws.rover-costume';
var ROVER_COSTUMES=[['none','None'],['night-interceptor','Night Interceptor'],['enterprise','Enterprise'],['batmobile','Batmobile']];
function roverAttachmentHTML(){
 var saved=lsGet(ROVER_COSTUME_KEY)||'none';
 var options=ROVER_COSTUMES.map(function(entry){
  return '<option value="'+entry[0]+'"'+(saved===entry[0]?' selected':'')+'>'+entry[1]+'</option>';
 }).join('');
 return '<section class="tile wide rover-attachment" data-rover-attachment'+(D.state&&D.state.rover_charge?'':' hidden')+'>'+
  '<div class="k"><span>Rover 6WD</span><span data-rover-link></span></div>'+
  '<label>Costume (this browser)<select aria-label="Rover 6WD costume" data-rover-costume>'+options+'</select></label></section>';
}
function paintRoverAttachment(){
 var rover=D.state&&D.state.rover_charge;
 document.querySelectorAll('[data-rover-attachment]').forEach(function(card){
  card.hidden=!rover;
  card.querySelector('[data-rover-link]').textContent=rover&&rover.state!=='unavailable'?'Telemetry available':'Link unverified';
 });
}
function bodyState(){
 return '<div class="insp-grid">'+roverAttachmentHTML()+'<div class="insp-live" data-live="state">'+stateHTML()+'</div></div>';
}
function btnOn(c,l,iconN,cmd,on,extra){
 return '<button class="btn'+(on?' on':'')+'" data-do="'+cmd+'"'+(on!=null?' aria-pressed="'+(on?'true':'false')+'"':'')+(D.busy[cmd]?' disabled':'')+(extra||'')+'>'+ic(iconN,'s')+l+'</button>';}
function rtCardHTML(){
 /* Issue #71: OpenAI Realtime test (guarded: mini, 60 s, 2 min/day). */
 var r=D.rt;var st,note,dis=false,armed=r&&r.armed;
 if(!r){st='…';note='Loading cost guard status.';dis=true;}
 else if(!r.enabled){st='Off';note='Disabled on the robot (REACHY_RT_ENABLED). Nothing reaches OpenAI.';dis=true;}
 else if(armed){st='Armed '+(r.arm_expires_in_s||0)+'s';note='Say “hey mycroft” now: one session, max '+Math.round(r.max_session_s)+' s.';}
 else{st=Math.round(r.remaining_s)+' s left today';note='Arms ONE session of max '+Math.round(r.max_session_s)+' s (gpt-realtime-mini, $'+(r.remaining_usd==null?'?':r.remaining_usd.toFixed(2))+' left today).';}
 return '<div class="card"><div class="lbl"><span>OpenAI test</span><span class="lk">'+esc(st)+'</span></div><div class="togs">'+
  '<button class="btn" data-testid="realtime-arm" data-do="'+(armed?'rt:disarm':'rt:arm')+'"'+((dis||D.busy['rt:arm']||D.busy['rt:disarm'])?' disabled':'')+'>'+(armed?'Cancel test':'Arm 60 s test')+'</button>'+
  '</div><div class="note">'+esc(note)+'</div></div>';
}
function ctlHTML(){
 var mi=modeInfo();var g=G();
 var restOff=!!(g.sleep_locked||g.motor_estop);
 var modes=[['moon','Sleep','mode:sleep',mi.k==='sleep',null],['person-standing','Rest','mode:rest',mi.k==='rest',restOff?' disabled title="Refused under lock or e-stop"':''],['person-standing','Statue','mode:statue',mi.k==='statue',null],['message-square','Chat','mode:chat',mi.k==='chat',null],['sparkles','Animated','mode:animated',false,null],['shield','Guard','mode:guard',mi.k==='guard',null]];
 var h='<div class="card span2"><div class="lbl"><span>Mode</span><span class="lk">'+ic(g.sleep_locked?'lock':'lock-open','s')+'Sleep lock '+(g.sleep_locked?'on':'off')+'</span></div><div class="modes" data-modes>'+
  modes.map(function(m){return btnOn(0,m[1],m[0],m[2],m[3],m[4]);}).join('')+'</div><div class="note">'+(g.sleep_locked?'Locked: say a wake word, then “unlock sleep”, or tap Chat.':'Tap a mode to switch. Voice works too: “go to sleep”, “okay nabu”.')+'</div></div>';
 h+='<div class="card"><div class="lbl"><span>Toggles</span></div><div class="togs">'+
  btnOn(0,'Allow chat','message-square','tog:chat',D.chatOn==null?null:!!D.chatOn)+
  btnOn(0,'Webcam','camera','tog:webcam',D.cam==null?null:!!(D.cam&&D.cam.enabled))+
  btnOn(0,'Wake words','ear','tog:listen',D.listening==null?null:!!D.listening)+
  btnOn(0,'Sound FX','volume-2','tog:sfx',D.sfx==null?null:!!D.sfx)+
  btnOn(0,'Objects','eye','tog:obj',D.obj==null?null:!!D.obj)+'</div></div>';
 h+='<div class="card"><div class="lbl"><span>Head</span></div><div class="headrow"><div class="col" style="flex-direction:row;gap:8px;flex-wrap:wrap"><button class="btn" data-do="head:reset"'+(D.busy['head:reset']?' disabled':'')+'>Reset head</button><button class="btn" data-do="head:stand"'+(D.busy['head:stand']?' disabled':'')+'>Stand straight</button></div></div></div>';
 var voice=(D.state&&D.state.current_persona&&D.state.current_persona.name)||'—';
 h+=rtCardHTML();
 h+='<div class="card optional"><div class="lbl"><span>Voice</span></div><div class="vrow">'+ic('theater','s')+'<b>'+esc(voice)+'</b><span>'+esc((D.state&&D.state.current_voice_engine)||'')+'</span><a class="btn" href="/glance">Change</a></div></div>';
 h+='<div class="card optional"><div class="lbl"><span>More</span></div><div class="linkrow"><a class="btn" href="/glance">Full /glance</a><a class="btn" href="/schedule">Schedule</a><a class="btn" href="/settings">Settings</a></div></div>';
 return h;
}
function bodyCtl(){return '<div class="ctl" data-live="ctl">'+ctlHTML()+'</div>';}
function _n(v,d){if(typeof v!=='number'||v!==v)return '—';var n=d==null?2:d;var s=v.toFixed(n);if(n>0)s=s.replace(/(\.\d*?)0+$/,'$1').replace(/\.$/,'');return s;}
function camHud(){
 var d=D.dash,mi=modeInfo();
 var mode=(d&&d.mode&&d.mode.label)||mi.l;
 var torque=(d&&d.mode&&d.mode.torque)!=null?d.mode.torque:(motorsShort()||'—');
 var pills='<span class="pill" data-testid="cam-mode">'+ic('radio','s')+esc(mode)+'</span>';
 pills+='<span class="pill" data-testid="cam-torque">tq '+esc(torque)+'</span>';
 var c=D.cam;pills+='<span class="pill">'+ic('camera','s')+(c?('stream '+(c.enabled?'on':'off')):'stream —')+'</span>';
 if(c&&c.rtsp_running)pills+='<span class="pill">rtsp up</span>';
 pills+=(D.camOn?'<span class="pill live">live</span>':'<span class="pill cam-live-st" data-testid="cam-live-st">Live off</span>');
 pills+='<button class="btn cam-live-btn" data-do="cam:view">'+ic(D.camOn?'x':'crosshair','s')+(D.camOn?'Stop':'Show')+'</button>';
 return pills;
}
function camDashFull(p,w,k,tr,sl){
 var h='<div class="cd-sec" data-testid="cam-peek"><span class="lbl">Peek</span>';
 h+='<span>y '+esc(_n(p.yaw_deg,1))+' · p '+esc(_n(p.pitch_deg,1))+' · r '+esc(_n(p.roll_deg,1))+'</span>';
 if(p.occluded===true)h+='<span class="pill warn">occ</span>';
 else if(p.occluded===false)h+='<span class="pill">clear</span>';
 h+='<span>unif '+esc(_n(p.bottom_uniformity,2))+'</span></div>';
 h+='<div class="cd-sec" data-testid="cam-gate"><span class="lbl">Gate</span>';
 if(w.parked)h+='<span class="pill warn">Sleep parks motion</span>';
 var have=w.available===true||w.stage1_ticks!=null||w.pose_runs!=null||w.diff_skips!=null;
 if(!have){h+='<span data-testid="cam-gate-na">n/a</span>';}
 else{
  h+='<span>t '+esc(w.stage1_ticks==null?'—':w.stage1_ticks)+' · m '+esc(w.stage1_motion==null?'—':w.stage1_motion)+'</span>';
  h+='<span>pose '+esc(w.pose_runs==null?'—':w.pose_runs)+' · skip '+esc(w.diff_skips==null?'—':w.diff_skips);
  if(w.skip_pct!=null)h+=' ('+esc(_n(w.skip_pct,0))+'%)</span>';else h+='</span>';
  h+='<span>Δ '+esc(_n(w.stage1_diff_mean,3))+'/'+esc(_n(w.stage1_diff_max,3))+' vs '+esc(_n(w.stage1_thresh!=null?w.stage1_thresh:k.wave_diff_thresh,3))+'</span>';
  if(w.settle===true||w.settle==='settle')h+='<span class="pill">settle</span>';
  if(w.reseed===true||w.reseed==='reseed')h+='<span class="pill">reseed</span>';
  h+='<span>th '+esc(_n(k.wave_diff_thresh,3))+' · set '+esc(_n(k.wave_settle_s,1))+'s · rs '+esc(_n(k.wave_reseed_s,0))+'s</span>';
 }
 h+='</div>';
 h+='<div class="cd-sec" data-testid="cam-track"><span class="lbl">Track</span>';
 if(tr){
  if(tr.track_fine_band_deg!=null)h+='<span>fine '+esc(_n(tr.track_fine_band_deg,0))+'°</span>';
  if(tr.track_torso_share!=null)h+='<span>share '+esc(_n(tr.track_torso_share,2))+'</span>';
  if(tr.track_torso_speed_deg!=null)h+='<span>spd '+esc(_n(tr.track_torso_speed_deg,0))+'°</span>';
  if(tr.track_head_recenter_deg!=null)h+='<span>rec '+esc(_n(tr.track_head_recenter_deg,0))+'°</span>';
 }else{h+='<span data-testid="cam-track-na">n/a</span>';}
 h+='</div>';
 h+='<div class="cd-sec" data-testid="cam-slack"><span class="lbl">Slack</span><span>img '+(sl.images==='on'?'on':'off')+'</span>';
 if(sl.pending)h+='<span class="pill">pending</span>';
 h+='</div>';
 return h;
}
function camDash(){
 var d=D.dash;
 if(!d)return '<div class="cd-sec" data-testid="cam-dash">…</div>';
 var p=d.peek||{},w=d.wave||{},k=(w.knobs)||{},tr=d.tracking,sl=d.slack||{};
 if(D.camOn){
  var occ=p.occluded===true?'occ (not clear)':(p.occluded===false?'clear':'clear —');
  var peekT='y '+_n(p.yaw_deg,1)+' · p '+_n(p.pitch_deg,1)+' · roll '+_n(p.roll_deg,1)+' · unif '+_n(p.bottom_uniformity,2)+' · '+occ;
  var gateT='t '+(w.stage1_ticks==null?'—':w.stage1_ticks)+' · m '+(w.stage1_motion==null?'—':w.stage1_motion)+' · pose '+(w.pose_runs==null?'—':w.pose_runs)+' · skip '+(w.diff_skips==null?'—':w.diff_skips)+' · Δ '+_n(w.stage1_diff_mean,3)+' · th '+_n(w.stage1_thresh!=null?w.stage1_thresh:k.wave_diff_thresh,3);
  if(w.parked)gateT='Sleep parks motion · '+gateT;
  var trackT=tr?('fine '+_n(tr.track_fine_band_deg,0)+'° · share '+_n(tr.track_torso_share,2)+' · spd '+_n(tr.track_torso_speed_deg,0)+'° · rec '+_n(tr.track_head_recenter_deg,0)+'°'):'fine — · share — · spd — · rec —';
  var slackT='img '+(sl.images==='on'?'on':'off')+' · '+(sl.pending?'pending':'pending no');
  var h='<div class="cd-sec" data-testid="cam-peek" title="'+esc(peekT)+'"><span class="lbl">Peek</span>';
  h+='<span>y '+esc(_n(p.yaw_deg,1))+' · p '+esc(_n(p.pitch_deg,1))+'</span></div>';
  h+='<div class="cd-sec" data-testid="cam-gate" title="'+esc(gateT)+'"><span class="lbl">Gate</span>';
  if(w.parked)h+='<span class="pill warn">Sleep parks motion</span>';
  else if(!(w.available===true||w.stage1_ticks!=null||w.pose_runs!=null))h+='<span data-testid="cam-gate-na">n/a</span>';
  else h+='<span>t '+esc(w.stage1_ticks==null?'—':w.stage1_ticks)+' · skip '+esc(w.diff_skips==null?'—':w.diff_skips)+'</span>';
  h+='</div>';
  h+='<div class="cd-sec" data-testid="cam-track" title="'+esc(trackT)+'"><span class="lbl">Track</span>';
  if(tr&&tr.track_fine_band_deg!=null)h+='<span>fine '+esc(_n(tr.track_fine_band_deg,0))+'°</span>';
  else h+='<span data-testid="cam-track-na">n/a</span>';
  h+='</div>';
  h+='<div class="cd-sec" data-testid="cam-slack" title="'+esc(slackT)+'"><span class="lbl">Slack</span><span>img '+(sl.images==='on'?'on':'off')+'</span></div>';
  h+='<button type="button" class="cd-more" data-do="cam:dash" aria-expanded="'+(D.camDashOpen?'true':'false')+'">'+(D.camDashOpen?'Less':'More')+'</button>';
  if(D.camDashOpen)h+='<div class="cd-pop" data-testid="cam-dash-pop">'+camDashFull(p,w,k,tr,sl)+'</div>';
  return h;
 }
 return camDashFull(p,w,k,tr,sl);
}
function camFoot(){
 return ic('camera')+'<span>'+(D.camOn?(D.camErr?'No video: '+esc(D.camErr):'Live view'):'Live view off')+'</span><button class="btn" data-do="cam:view">'+ic(D.camOn?'x':'crosshair','s')+(D.camOn?'Stop':'Show')+'</button>';
}
function bodyCam(){
 return '<div class="camwrap cam '+(D.camOn?'live':'off')+'"><div class="camslot" data-camslot><div class="camph" data-testid="cam-placeholder" aria-hidden="true">cam</div></div><div class="camhud" data-live="camhud">'+camHud()+'</div><div class="camdash" data-live="camdash" data-testid="cam-dash">'+camDash()+'</div><div class="camfoot" data-live="camfoot">'+camFoot()+'</div></div>';
}
var ORB_OPEN='<g fill="#1d1208"><ellipse cx="36" cy="46" rx="6.2" ry="8.4"/><ellipse cx="64" cy="46" rx="6.2" ry="8.4"/></g><g fill="#fff"><circle cx="38" cy="43" r="2"/><circle cx="66" cy="43" r="2"/></g><path d="M40 64 Q50 70 60 64" fill="none" stroke="#1d1208" stroke-width="2.4" stroke-linecap="round"/>';
var ORB_SLEEP='<path d="M29 47 Q36 52 43 47 M57 47 Q64 52 71 47" fill="none" stroke="#1d1208" stroke-width="2.6" stroke-linecap="round"/><path d="M43 65 Q50 68 57 65" fill="none" stroke="#1d1208" stroke-width="2.2" stroke-linecap="round"/>';
function faceHTML(){
 var mi=modeInfo();var sleeping=mi.k==='sleep'||mi.k==='offline';var last=null;
 (D.transcript||[]).forEach(function(r){if(r.announce_text||r.text)last=r;});
 var sub=D.state?(motorsText()+' · '+wakeText()):'waiting for the robot';
 return '<div class="orb-wrap'+(sleeping?' asleep':'')+'"><span class="ring r2"></span><span class="ring r1"></span><div class="orb"><svg viewBox="0 0 100 100" aria-hidden="true">'+(sleeping?ORB_SLEEP:ORB_OPEN)+'</svg></div></div>'+
  '<div class="ft">'+esc(mi.face)+'</div><div class="fs">'+esc(sub)+'</div>'+(last?'<div class="fr"><b>'+(last.announce_text?'Reachy':'Heard')+'</b>'+esc(last.announce_text||last.text)+'</div>':'');
}
function bodyFace(){return '<div class="pc face-pc" style="position:absolute;inset:0" data-live="face">'+faceHTML()+'</div>';}
function bodyLab(){
 return '<div class="lab"><div class="hero">'+ic('flask-conical')+'<div><b>Experimental · <span class="pvw">preview</span></b>Embedding the Lab here is a follow-up. These open the existing pages.</div></div><div class="items">'+
 '<a class="it2" href="/lab">'+ic('flask-conical','s')+'Lab<span class="badge">open</span></a>'+
 '<a class="it2" href="/diary">'+ic('book-open','s')+'Activity diary<span class="badge">open</span></a>'+
 '<a class="it2" href="/health/panel">'+ic('activity','s')+'Health<span class="badge">open</span></a>'+
 '<a class="it2" href="/glance">'+ic('sliders-horizontal','s')+'Full /glance<span class="badge">open</span></a></div></div>';
}
function bodyVoice(){
 return '<div class="voice-pane" data-live="voice">'+
   '<div class="voice-header">'+
     ic('mic')+'<b>Voice Profiles</b>'+
     '<span class="pvw">preview</span>'+
   '</div>'+
   '<div class="voice-controls">'+
     '<div class="voice-field">'+
       '<label for="voice-level">Level</label>'+
       '<select id="voice-level">'+
         '<option value="default">Default</option>'+
         '<option value="mode">Mode</option>'+
         '<option value="wake">Wake Word</option>'+
       '</select>'+
     '</div>'+
     '<div class="voice-field" id="voice-identifier-wrap" style="display:none">'+
       '<label for="voice-identifier">Identifier</label>'+
       '<select id="voice-identifier"></select>'+
     '</div>'+
   '</div>'+
   '<div class="voice-fields" id="voice-fields"></div>'+
   '<div class="voice-actions">'+
     '<button class="btn" data-do="voice:save">'+ic('save','s')+'Save</button>'+
     '<button class="btn" data-do="voice:delete">'+ic('trash-2','s')+'Delete</button>'+
   '</div>'+
 '</div>';
}
function bodyScore(head){return '<div class="score-host" data-head="'+(head||'none')+'"></div>';}
function bodyOf(id){return {talk:bodyTalk,state:bodyState,ctl:bodyCtl,cam:bodyCam,face:bodyFace,lab:bodyLab,score:bodyScore,voice:bodyVoice}[id]();}
function pcClass(id){return (id==='ctl'||id==='state')?'pc scroll':(id==='cam'?'':(id==='face'?'':'pc'));}

/* ---- pane header ---- */
function scoreHeadExtra(){var nn=nowNext();return '<span class="psub fill keep"><span class="sum" data-live="scoresum"><b>Now</b> '+esc(nn.now)+' <span class="nx">&nbsp;&nbsp;<b>Next</b> '+esc(nn.next)+'</span></span></span>'+
  '<div class="legend"><span><i class="p"></i>past</span><span><i class="n"></i>now</span></div><button class="btn follow mini-btn" type="button" data-follow>'+ic('crosshair','s')+'<span>Follow now</span></button>';}
var SUB={talk:ic('ear','s')+'Voice-first · read-only',state:ic('radio','s')+'live',cam:'on request',ctl:'same as /glance',face:'orb · follows state',lab:'<span class="pvw">preview</span>',voice:'<span class="pvw">preview</span>'};
function paneEl(id,slot){
 var P=PANES[id];var maxed=S.max===id;
 var h='<section class="pane'+(maxed?' maxed':'')+'" data-p="'+id+'" data-slot="'+esl(slot||id)+'" aria-label="'+P.t+'"><header class="ph">'+((CLS==='desktop'||CLS==='ultrawide')&&id!=='score'?'<span class="grip" title="Drag to swap places" role="img" aria-label="Drag handle">'+ic('grip-vertical')+'</span>':'')+'<span class="ttl">'+ic(P.i)+P.t+'</span>';
 if(id==='score')h+=scoreHeadExtra();else h+='<span class="psub">'+SUB[id]+'</span>';
 h+='<span class="acts"><button class="pbtn" data-act="min" title="Minimise to picker" aria-label="Minimise '+P.t+'">'+ic('minus')+'</button><button class="pbtn" data-act="max" title="'+(maxed?'Restore':'Maximise')+'" aria-label="'+(maxed?'Restore ':'Maximise ')+P.t+'">'+ic(maxed?'minimize-2':'maximize-2')+'</button><button class="pbtn x" data-act="close" title="Close pane" aria-label="Close '+P.t+'">'+ic('x')+'</button></span></header>';
 h+='<div class="pb" data-body="'+id+'">'+((id==='cam')?bodyCam():(id==='face'?bodyFace():'<div class="'+pcClass(id)+'">'+bodyOf(id)+'</div>'))+'</div></section>';
 return h;
}
var SLOT_OF={};
function sizeKey(path){return S.preset+'|'+CLS+'|'+VIS.join(',')+'|'+path;}
function nodeEl(n,path){
 path=path||'r';
 if(typeof n==='string')return paneEl(n,SLOT_OF[n]);
 var h='<div class="grp '+n.d+'">';
 n.k.forEach(function(c,i){
   if(i)h+='<div class="split '+(n.d==='row'?'v':'h')+'" role="separator" aria-orientation="'+(n.d==='row'?'vertical':'horizontal')+'" title="Drag to resize" tabindex="0"></div>';
   var p=path+'.'+i;var inner=nodeEl(c[1],p);var saved=S.sizes[sizeKey(p)];
   h+='<div style="display:flex;min-width:0;min-height:0;'+(saved?'flex:'+saved:sizeStyle(c[0]))+'" data-f="'+(typeof c[0]==='string'?'':c[0])+'" data-path="'+p+'">'+inner+'</div>';
 });
 return h+'</div>';
}
function thumb(n){
 if(typeof n==='string')return '<i class="tp '+(n==='score'?'sc':(n==='cam'?'ca':(n==='talk'?'ta':'')))+'"></i>';
 return '<div class="tg '+(n.d==='col'?'col':'')+'">'+n.k.map(function(c){var f=typeof c[0]==='string'?parseFloat(c[0])/60:c[0];return '<div style="flex:'+f+' 1 0;display:flex;min-width:0;min-height:0">'+thumb(c[1])+'</div>';}).join('')+'</div>';
}
function chipState(id){if(VIS.indexOf(id)>=0)return 'open';return S.min.indexOf(id)>=0?'min':'closed';}

/* ---- chrome ---- */
function statusHTML(){var mi=modeInfo();
 var sc=(D.state&&D.state.processing_scope)||(D.state&&D.state.header&&D.state.header.processing_scope)||'lan';
 return '<span class="dot '+mi.dot+'"></span><span>'+esc(mi.l)+'</span>'
  +'<span class="muted" data-testid="ws-processing-scope"> · '+esc(String(sc))+'</span>'
  +(motorsShort()?'<span class="muted">· motors '+motorsShort()+'</span>':'')+(!D.auth?'<span class="muted">· sign-in needed</span>':'');
}
function estopHTML(){
 var h='';if(G().motor_estop)h+='<button class="btn reen" data-do="reenable" title="Clear the e-stop latch">Re-enable<span class="long"> motors</span></button>';
 return h+'<button class="estop" data-do="estop" aria-label="Emergency stop">'+ic('octagon-x')+'E-STOP</button>';
}
function headerHTML(){
 var phone=CLS==='phone';
 var h='<header class="top"><span class="nm">Reachy</span>';
 h+='<span class="status" data-live="status">'+statusHTML()+'</span>';
 h+='<span class="sp"></span>';
 if(!phone){
   var lbl=PRESET_NAMES[S.preset];
   if(CLS==='tablet-portrait')h+='<button class="btn layoutbtn" data-menu="presets">'+ic('layout-grid','s')+'<b>'+lbl+'</b>'+ic('chevron-down','s')+'</button>';
   else h+='<button class="btn layoutbtn" data-menu="presets" aria-haspopup="menu">'+ic('layout-grid','s')+'<span class="muted">Layout</span><b>'+lbl+'</b>'+ic('chevron-down','s')+'</button>';
   h+='<button class="btn icon" data-theme-toggle title="Theme" aria-label="Toggle theme">'+ic('sun')+'</button>';}
 h+='<span class="estopwrap" data-live="estop">'+estopHTML()+'</span></header>';
 return h;
}
function pickbarHTML(){
 var open=ORDER.filter(function(id){return chipState(id)==='open';}).length;
 var h='<div class="pickbar"><span class="lbl">Panes</span>';
 ORDER.forEach(function(id,i){var st=chipState(id);var P=PANES[id];
   h+='<button class="pchip '+st+'" data-chip="'+id+'" aria-pressed="'+(st==='open')+'" title="'+(st==='open'?'Close':'Open')+' '+P.t+' (Alt+'+(i+1)+')">'+ic(P.i)+P.s+(st==='open'?'<span class="st"></span>':(st==='min'?'<span class="st"></span>':''))+'<kbd style="margin-left:2px;padding:1px 5px">'+(i+1)+'</kbd></button>';});
 h+='<button class="pchip add" data-menu="add" aria-haspopup="menu">'+ic('plus')+'Add pane</button>';
 h+='<span class="rt"><span class="hint-k">'+ic('keyboard','s')+'<kbd>Alt</kbd>+<kbd>1–7</kbd> toggle</span><span><b>'+open+'</b> of 7 open</span></span></div>';
 return h;
}
function dockHTML(){
 var h='<nav class="dock" aria-label="Pane switcher"><span class="lbl">Dock</span>';
 ORDER.forEach(function(id){var st=chipState(id);var P=PANES[id];h+='<button class="dchip '+(st==='open'?'open':'closed')+'" data-chip="'+id+'" aria-pressed="'+(st==='open')+'">'+ic(P.i)+P.s+'</button>';});
 h+='<span class="rt"><span>Tap a closed pane to swap it in</span><span><b>'+(VIS.length-(VIS.indexOf('score')>=0?1:0))+'</b> panes + Score strip</span></span></nav>';
 return h;
}
function switcherHTML(openIds){
 var h='<nav class="switcher" aria-label="Pane switcher">';
 ORDER.forEach(function(id){var P=PANES[id];var on=openIds.indexOf(id)>=0;h+='<button class="sw '+(on?'open':'')+'" data-chip="'+id+'" aria-pressed="'+on+'">'+ic(P.i)+P.s+'</button>';});
 return h+'</nav>';
}
function railHTML(openIds){
 var h='<nav class="rail" aria-label="Pane switcher">';
 ORDER.forEach(function(id){var P=PANES[id];var ix=openIds.indexOf(id);h+='<button class="sw '+(ix>=0?'open':'')+'" data-chip="'+id+'" aria-pressed="'+(ix>=0)+'" title="Tap: show in pane 2 · long-press: show in pane 1">'+ic(P.i)+P.s+(ix>=0?(id==='score'?'':'<span class="n">'+(ix+1)+'</span>'):'')+'</button>';});
 h+='<span class="sp"></span><button class="sw pre" data-menu="presets">'+ic('layout-grid')+'Layout</button><button class="sw pre" data-theme-toggle>'+ic('sun')+'Theme</button></nav>';
 return h;
}
function presetAvailable(k){if(k==='everything'&&(CLS==='tablet-landscape'||CLS==='tablet-portrait'||CLS==='phone'))return false;return TREES[CLS]?!!TREES[CLS][k]:true;}
function presetsMenu(){
 var cls=CLS;var T=TREES[cls];var items='';
 PRESET_KEYS.forEach(function(k,i){
  var tree=T?T[k]:null;var dis=!presetAvailable(k);var sel=(k===S.preset);
  var th=tree?thumb(tree):'<div class="tg"><i class="tp"></i></div>';
  items+='<div class="mi '+(sel?'sel':'')+(dis?' dis':'')+'" role="menuitemradio" tabindex="0" data-preset="'+k+'" aria-checked="'+sel+'"><span class="tn">'+th+'</span><span class="tx"><b>'+PRESET_NAMES[k]+'</b><span>'+(PRESET_DESC[cls]||PRESET_DESC.desktop)[k]+'</span></span>'+(sel?ic('check','ck'):'<span class="kk"><kbd>Alt</kbd><kbd>⇧</kbd><kbd>'+(i+1)+'</kbd></span>')+'</div>';
 });
 return '<div class="menu" id="menu" role="menu"><div class="mh"><span class="lbl">Layout presets</span><span class="sub">'+CLS_NAME[CLS]+'</span></div>'+items+
  '<div class="mf">'+ic('bookmark')+'<span>Remembered for <b>this device class</b> ('+CLS_NAME[CLS]+', '+CLS_VP[CLS]+'). Other devices keep their own.</span></div></div>';
}
function addMenu(){
 var cl=ORDER.filter(function(id){return chipState(id)!=='open';});
 var rows=cl.length?cl.map(function(id){var P=PANES[id];return '<div class="mi" role="menuitem" tabindex="0" data-addpane="'+id+'">'+ic(P.i,'lead')+'<span class="tx"><b>'+P.t+(chipState(id)==='min'?' <span class="badge pend">minimised</span>':'')+'</b><span>'+P.d+'</span></span><span class="btn" style="height:26px">Open</span></div>';}).join(''):'<div class="mi dis"><span class="tx"><b>All 7 panes are open</b><span>Close one with ✕ to see it here.</span></span></div>';
 return '<div class="menu" id="menu" role="menu"><div class="mh"><span class="lbl">Closed panes</span><span class="sub">'+cl.length+' available</span></div>'+rows+'<div class="mf">'+ic('info')+'<span>Reopened panes return to their default slot in this layout.</span></div></div>';
}

/* ---- phone ---- */
var PH_TABS=['talk','state','score','ctl','more'];
var PH_LBL={talk:['message-square','Talk'],state:['gauge','State'],score:['audio-lines','Score'],ctl:['sliders-horizontal','Controls'],more:['ellipsis','More']};
function recentEvents(n){return (D.events||[]).filter(function(e){return e.ts<=nowS()+1;}).slice(-n).reverse();}
function agendaHTML(){
 var ev=recentEvents(6);
 var h='<div class="grp-l"><span class="lbl">Latest</span><span style="font-size:11px;color:var(--muted)">'+ev.length+' recent · queue is a preview</span></div>';
 if(!ev.length)return h+'<div class="ag"><span class="tx" style="color:var(--muted)">Nothing yet</span></div>';
 return h+ev.map(function(q){var c=q.lane==='moves'?'moves':(q.lane==='say'?'say':'sense');var i=q.lane==='moves'?'person-standing':(q.lane==='say'?'volume-2':'radio');
  return '<div class="ag lane-'+c+' past">'+ic(i)+'<span class="tx">'+esc(q.label)+'</span><span class="tm">'+esc(ago(q.ts))+'</span></div>';}).join('');
}
function miniHTML(){
 var mi=modeInfo();var g=G();var last=recentEvents(1)[0];
 return '<div class="r1"><span class="status"><span class="dot '+mi.dot+'"></span><span>'+esc(mi.l)+'</span>'+(motorsShort()?'<span class="muted">· motors '+motorsShort()+'</span>':'')+'</span><span class="mchips"><span class="mchip">'+ic(g.sleep_locked?'lock':'lock-open')+'lock '+(g.sleep_locked?'on':'off')+'</span><span class="mchip">'+ic('ear')+esc(g.wake_word_armed===false?'wake off':((D.wake&&D.wake.default)||'wake').replace(/_/g,' '))+'</span></span></div>'+
  '<div class="r2"><span class="ldot"></span><span class="nx"><b>Last</b> '+(last?esc(last.label):'nothing yet')+'</span><span class="in">'+(last?esc(ago(last.ts)):'')+'</span></div>';
}
function phoneHTML(){
 var tab=S.tab==='controls'?'ctl':S.tab;if(PH_TABS.indexOf(tab)<0)tab='talk';S.tab=tab;
 var idx=PH_TABS.indexOf(tab);
 var title=tab==='more'?'More':PANES[tab].t;var iconN=tab==='more'?'ellipsis':PANES[tab].i;
 var dots='<span class="dots" aria-label="Pane '+(idx+1)+' of 5">'+PH_TABS.map(function(t,i){return '<i class="'+(i===idx?'on':'')+'"></i>';}).join('')+'</span>';
 var body='';
 if(tab==='more'){
  if(S.more&&PANES[S.more]){var mp=PANES[S.more];title=mp.t;iconN=mp.i;
    body='<button class="backrow" data-back>'+ic('chevron-left','s')+'More</button><div class="pb" data-body="'+S.more+'">'+(S.more==='cam'?bodyCam():(S.more==='face'?bodyFace():'<div class="pc">'+bodyLab()+'</div>'))+'</div>';}
  else body='<div class="pb"><div class="pc scroll"><div class="morelist">'+
   '<button class="mcard" data-more="cam"><span class="thumb cam"></span><span class="tx"><b>Camera</b><span>Live view, starts only when you ask</span></span>'+ic('chevron-right')+'</button>'+
   '<button class="mcard" data-more="face"><span class="thumb"><span class="orb2"></span></span><span class="tx"><b>Ambient face</b><span>The orb, full screen</span></span>'+ic('chevron-right')+'</button>'+
   '<button class="mcard" data-more="lab"><span class="thumb">'+ic('flask-conical')+'</span><span class="tx"><b>Lab</b><span>Experimental · preview</span></span>'+ic('chevron-right')+'</button>'+
   '<div class="morerows"><button class="mrow" data-theme-toggle>'+ic('sun')+'Theme<span class="v">'+(document.documentElement.getAttribute('data-theme')==='light'?'Light':'Dark')+'</span></button><a class="mrow" href="/glance">'+ic('sliders-horizontal')+'Full /glance<span class="v">'+ic('chevron-right','s')+'</span></a><a class="mrow" href="/settings">'+ic('settings')+'Settings<span class="v">'+ic('chevron-right','s')+'</span></a></div>'+
   '</div></div></div>';
 }else if(tab==='score'){
  body='<div class="agenda" data-live="agenda">'+agendaHTML()+'</div><div class="phone-score pb" data-body="score">'+bodyScore('inline')+'</div>';
 }else body='<div class="pb" data-body="'+tab+'"><div class="'+pcClass(tab)+'">'+bodyOf(tab)+'</div></div>';
 var h='<div class="phone-pane" data-p="'+tab+'"><header class="ph"><span class="ttl">'+ic(iconN)+title+'</span><span class="swipe">'+ic('arrow-left-right')+'swipe</span>'+dots+'</header>'+body+'</div>';
 h+='<div class="mini" data-live="mini" aria-label="Status">'+miniHTML()+'</div>';
 var recent=(D.events||[]).filter(function(e){return e.ts>nowS()-60;}).length;
 h+='<nav class="tabbar" aria-label="Panes">'+PH_TABS.map(function(t){var p=PH_LBL[t];return '<button class="tab '+(t===tab?'on':'')+'" data-tab="'+t+'" aria-current="'+(t===tab?'page':'false')+'">'+ic(p[0])+p[1]+(t==='score'&&recent?'<span class="bdg" data-live="bdg">'+recent+'</span>':'')+'</button>';}).join('')+'</nav>';
 return h;
}

/* ---- tablet ---- */
function tabletP(){
 var pri=S.p1;if(!PANES[pri]||pri==='score')pri='talk';
 var dockOpen=S.dock!=='collapsed';
 VIS=[pri].concat(dockOpen?['score']:[]);
 var ws='<main class="ws" style="flex-direction:column;gap:0">'+
  '<div style="display:flex;flex:1 1 0;min-height:0;min-width:0">'+paneEl(pri)+'</div>'+
  '<div class="split h" role="separator" aria-orientation="horizontal" tabindex="0"></div>'+
  '<div style="display:flex;min-width:0;min-height:0;'+(dockOpen?'flex:0 0 250px':'flex:0 0 64px')+'">'+paneEl('score')+'</div></main>';
 return headerHTML()+ws+switcherHTML(VIS);
}
function tabletL(){
 var a=PANES[S.p1]?S.p1:'talk',b=PANES[S.p2]?S.p2:'state';if(a==='score')a='talk';if(b==='score')b='state';if(a===b)b=ORDER.filter(function(x){return x!==a&&x!=='score';})[0];
 var tree=S.preset==='focus'?C([1,a],['60px','score']):C([1,R([1,a],[1,b])],['232px','score']);   /* Focus = one pane */
 if(S.dock==='collapsed'&&S.preset!=='focus')tree=C([1,tree.k[0][1]],['60px','score']);
 VIS=leaves(tree);
 var ws='<main class="ws" style="flex:1 1 0">'+nodeEl(prune(tree,[]))+'</main>';
 return headerHTML()+'<div style="display:flex;flex:1 1 0;min-height:0;min-width:0">'+railHTML(VIS)+ws+'</div>';
}

/* ---- render ---- */
var RO=null;var VIS=[];
function render(){
 var app=document.getElementById('app');var h='';
 detachCam();
 VIS=[];SLOT_OF={};
 if(CLS==='phone'){h+=phoneHTML();h=headerHTML()+h;}
 else if(CLS==='tablet-portrait'){h+=tabletP();}
 else if(CLS==='tablet-landscape'){h+=tabletL();}
 else{
  var base=treeFor();var rel=relabel(base);
  (function(a,b){var la=leaves(a),lb=leaves(b);la.forEach(function(s,i){SLOT_OF[lb[i]]=s;});})(base,rel);
  var hide=S.closed.concat(S.min);
  if(CLS==='laptop'&&S.slots){rel=C([1,R([1.45,S.slots[0]],[1,C([1.3,S.slots[1]],[1,S.slots[2]])])],['224px','score']);}
  var tree=prune(rel,hide);VIS=tree?leaves(tree):[];
  h+=headerHTML();
  if(CLS==='desktop'||CLS==='ultrawide')h+=pickbarHTML();
  h+='<main class="ws">'+(tree?nodeEl(tree):'<div class="noPanes">No panes open. Choose a layout preset or add a pane.</div>')+'</main>';
  if(CLS==='laptop')h+=dockHTML();
 }
 if(S.menu==='presets')h+=presetsMenu();
 if(S.menu==='add')h+=addMenu();
 h+='<div class="toast" data-live="toast" role="status" aria-live="polite"></div>';
 app.innerHTML=h;
 document.documentElement.setAttribute('data-cls',CLS);
 post();
}
function placeMenu(){var m=document.getElementById('menu');if(!m)return;var a=document.querySelector('[data-menu="'+S.menu+'"]');if(!a)return;var r=a.getBoundingClientRect();var w=m.offsetWidth;var left=S.menu==='presets'?Math.min(innerWidth-w-8,Math.max(8,r.right-w)):Math.max(8,Math.min(innerWidth-w-8,r.left));if(CLS==='tablet-landscape'&&S.menu==='presets')left=Math.min(innerWidth-w-8,Math.max(8,r.right+8));m.style.left=left+'px';m.style.right='auto';m.style.top=(r.bottom+6)+'px';if(CLS==='tablet-landscape'&&a.closest('.rail')){m.style.top=Math.max(8,r.top-m.offsetHeight+r.height)+'px';m.style.left=(r.right+8)+'px';}
 var f=m.querySelector('.mi:not(.dis)');if(f&&!m._focused){m._focused=true;try{f.focus({preventScroll:true});}catch(e){}}}
function post(){
 if(RO)RO.disconnect();
 RO=new ResizeObserver(function(es){es.forEach(function(e){fitScore(e.target);});});
 document.querySelectorAll('.pb[data-body="score"]').forEach(function(pb){fitScore(pb,true);RO.observe(pb);});
 document.querySelectorAll('.chat-scroll').forEach(function(c){c.scrollTop=c.scrollHeight;});
 mountCam();placeMenu();paintToast();
}
function commit(){saveLayout();render();}

/* ---- camera: reuse /camera/stream.mjpg and its auth; only on request ---- */
var CAM_IMG=document.createElement('img');CAM_IMG.className='camimg';CAM_IMG.alt='Live camera view';
CAM_IMG.addEventListener('error',function(){if(D.camOn){D.camErr='stream unavailable (off, or robot asleep)';paintCam();}});
CAM_IMG.addEventListener('load',function(){if(D.camErr){D.camErr=null;paintCam();}});
function detachCam(){if(CAM_IMG.parentNode)CAM_IMG.parentNode.removeChild(CAM_IMG);}
function mountCam(){
 var slot=document.querySelector('[data-camslot]');
 if(D.camOn&&slot){slot.appendChild(CAM_IMG);}
}
function camToggle(){
 D.camOn=!D.camOn;D.camErr=null;if(!D.camOn)D.camDashOpen=false;
 if(D.camOn){var u=new URL('/camera/stream.mjpg',location.origin);var t=Q.get('token');if(t)u.searchParams.set('token',t);u.searchParams.set('ws',String(Date.now()));CAM_IMG.src=u.toString();}
 else{CAM_IMG.removeAttribute('src');}
 mountCam();if(!D.camOn)detachCam();paintCam();
}

/* ---- painting (no full re-render, so scroll, focus and the stream survive) ---- */
// Keep the active touch target attached so touchend reaches the swipe handler.
var phoneSwipeTarget=null;
function paintHTML(el,html){
 if(el._h===html||(phoneSwipeTarget&&el.contains(phoneSwipeTarget)))return false;
 el._h=html;el.innerHTML=html;return true;
}
function paintToast(){document.querySelectorAll('[data-live="toast"]').forEach(function(el){var t=D.toast&&Date.now()-D.toast.ts<6000?D.toast.m:'';el.textContent=t;el.classList.toggle('show',!!t);});}
function toast(m){D.toast={m:m,ts:Date.now()};paintToast();clearTimeout(toast._t);toast._t=setTimeout(paintToast,6200);}
function placeCamPop(){
 document.querySelectorAll('.cd-pop').forEach(function(pop){
  pop.classList.remove('down');
  pop.style.maxHeight='';
  var pane=pop.closest('.pane, .phone-pane');
  if(!pane)return;
  var host=pane.querySelector('.pb')||pane;
  var pr=host.getBoundingClientRect();
  var dash=pop.parentElement.getBoundingClientRect();
  var above=dash.top-pr.top-6,below=pr.bottom-dash.bottom-6;
  if(above>=120||above>=below){
   if(above>40)pop.style.maxHeight=Math.floor(above)+'px';
  }else{
   pop.classList.add('down');
   if(below>40)pop.style.maxHeight=Math.floor(below)+'px';
  }
 });
}
function paintCam(){
 document.querySelectorAll('.camwrap').forEach(function(e){e.classList.toggle('live',!!D.camOn);e.classList.toggle('off',!D.camOn);});
 document.querySelectorAll('[data-live="camhud"]').forEach(function(e){paintHTML(e,camHud());});
 document.querySelectorAll('[data-live="camdash"]').forEach(function(e){paintHTML(e,camDash());});
 document.querySelectorAll('[data-live="camfoot"]').forEach(function(e){paintHTML(e,camFoot());});
 placeCamPop();
}
function paintVoice(){
document.querySelectorAll('[data-live="voice"]').forEach(function(root){
 var levelSel=root.querySelector('#voice-level');
 var idWrap=root.querySelector('#voice-identifier-wrap');
 var idSel=root.querySelector('#voice-identifier');
 var fieldsBox=root.querySelector('#voice-fields');
 if(!levelSel)return;
 if(levelSel.value!==D.voiceLevel)levelSel.value=D.voiceLevel;
 if(idWrap)idWrap.style.display=(D.voiceLevel==='default')?'none':'';
 if(idSel){
  var choices=[];
  if(D.voiceLevel==='mode'){var modes=(D.voiceProfiles&&Object.keys(D.voiceProfiles).filter(function(k){return k.indexOf("mode:")===0;}))||[];
    choices=modes.map(function(k){return [k.slice(5),k.slice(5)];});}
  else if(D.voiceLevel==='wake'){var wks=(D.voiceProfiles&&Object.keys(D.voiceProfiles).filter(function(k){return k.indexOf("wake:")===0;}))||[];
    choices=wks.map(function(k){return [k.slice(5),k.slice(5)];});}
  if(JSON.stringify(choices)!==idSel.dataset.ch){
   idSel.dataset.ch=JSON.stringify(choices);
   idSel.innerHTML=choices.map(function(c){return '<option value="'+esc(c[0])+'">'+esc(c[1])+'</option>';}).join('');
  }
  if(choices.length&&!choices.some(function(c){return c[0]===D.voiceIdentifier;}))D.voiceIdentifier=choices[0][0];
  if(idSel.value!==(D.voiceIdentifier||''))idSel.value=D.voiceIdentifier||'';
 }
 if(fieldsBox){
  var fields=['pipeline','stt','llm','llm_fallback','tts','diarizer','persona'];
  var cur_values={};
  var resolved=(D.voiceProfiles&&D.voiceProfiles[D.voiceLevel+':'+(D.voiceLevel==='default'?'':(D.voiceIdentifier||''))])||null;
  fields.forEach(function(f){
   var opts=(D.voiceOptions&&D.voiceOptions[f])||[];
   var cur=resolved?((resolved.profile&&resolved.profile[f])||''):'';
   cur_values[f]=cur;
   var src=resolved?(resolved.sources&&resolved.sources[f])||'':'';
   var miss=resolved&&resolved.missing&&resolved.missing[f];
   var html='<div class="voice-field">'+
     '<label for="voice-f-'+f+'">'+esc(f)+(src==='env'?' <span class="badge">env</span>':'')+(miss?' <span class="badge warn">stale: '+esc(miss)+'</span>':'')+'</label>'+
     '<select id="voice-f-'+f+'" data-vf="'+f+'">'+
      '<option value="">— inherit —</option>'+
      opts.map(function(o){return '<option value="'+esc(o.id)+'"'+(o.allowed===false?' disabled':'')+'>'+esc(o.label)+(o.egress&&o.egress!=='device'?' · '+esc(o.egress):'')+(o.health&&o.health!=='ok'?' ('+esc(o.health)+')':'')+'</option>';}).join('')+
     '</select></div>';
   fieldsBox.insertAdjacentHTML('beforeend',html);
  });
  fields.forEach(function(f){
   var sel=fieldsBox.querySelector('#voice-f-'+f);
   if(sel)sel.value=cur_values[f];
  });
 }
});
}

function paintAll(){
 document.querySelectorAll('[data-live="status"]').forEach(function(e){paintHTML(e,statusHTML());});
 document.querySelectorAll('[data-live="estop"]').forEach(function(e){paintHTML(e,estopHTML());});
 document.querySelectorAll('[data-live="talk"]').forEach(function(sc){var col=sc.querySelector('.chat-col');if(!col)return;var near=sc.scrollHeight-sc.scrollTop-sc.clientHeight<60;if(paintHTML(col,chatHTML())&&near)sc.scrollTop=sc.scrollHeight;});
 document.querySelectorAll('[data-live="state"]').forEach(function(e){paintHTML(e,stateHTML());});
 paintRoverAttachment();
 document.querySelectorAll('[data-live="ctl"]').forEach(function(e){paintHTML(e,ctlHTML());});
 document.querySelectorAll('[data-live="face"]').forEach(function(e){paintHTML(e,faceHTML());});
 document.querySelectorAll('[data-live="mini"]').forEach(function(e){paintHTML(e,miniHTML());});
 document.querySelectorAll('[data-live="agenda"]').forEach(function(e){paintHTML(e,agendaHTML());});
 document.querySelectorAll('[data-live="scoresum"]').forEach(function(e){var nn=nowNext();paintHTML(e,'<b>Now</b> '+esc(nn.now)+' <span class="nx">&nbsp;&nbsp;<b>Next</b> '+esc(nn.next)+'</span>');});
 paintCam();paintVoice();
 SCORE=buildScore();D.evVer++;
 document.querySelectorAll('.pb[data-body="score"]').forEach(function(pb){fitScore(pb);});
}

/* ---- polling ---- */
var TICK=0;
function pollOnce(){
 if(document.hidden)return Promise.resolve();
 TICK++;var slow=(TICK%4===1);
 var jobs=[
  jget('/state').then(function(j){
   D.state=j;D.net=true;D.firstOk=true;
   clearTimeout(roverExpiry);
   if(j.rover_charge&&!j.rover_charge.locked)roverExpiry=setTimeout(function(){
    roverStatusLost();paintAll();
   },3200);
  }).catch(function(e){roverStatusLost();throw e;}),
  jget('/transcript?limit=40').then(function(j){D.transcript=(j&&j.events)||[];}),
  jget('/events?since_s=70&limit=200').then(function(j){D.events=j.events||[];D.lanes=j.lanes_live||D.lanes;if(typeof j.ts_now==='number')D.offset=j.ts_now-Date.now()/1000;}),
  jget('/debug/camera_dash').then(function(j){D.dash=j;})
 ];
 if(slow)jobs=jobs.concat([
  jget('/audio/volume').then(function(j){D.vol=(j&&typeof j.volume_pct==='number')?Math.round(j.volume_pct):null;}),
  jget('/listening').then(function(j){D.listening=!!j.enabled;}),
  jget('/control/conversation').then(function(j){D.chatOn=!!j.enabled;}),
  jget('/camera/stream').then(function(j){D.cam=j;}),
  jget('/realtime/status').then(function(j){D.rt=j;}),
  jget('/primitives/animation_audio').then(function(j){D.sfx=!!j.enabled;}),
  jget('/config/guard_express').then(function(j){D.obj=!!(j.value&&j.value.enabled);}),
  jget('/wake_words/armed').then(function(j){D.wake=j;})
 ]);
 jobs.push(
  jget('/voice_profiles').then(function(j){D.voiceProfiles=j;}),
  jget('/voice_profiles/options').then(function(j){D.voiceOptions=j.options||{};})
 );
 return Promise.all(jobs.map(function(p){return p.catch(function(e){if(e&&e.message!=='auth'){if(String(e.message)==='Failed to fetch')D.net=false;}});})).then(function(){paintAll();});
}
var POLL_T=null;
function startPolling(){clearInterval(POLL_T);pollOnce();POLL_T=setInterval(pollOnce,2500);}
document.addEventListener('visibilitychange',function(){if(!document.hidden)pollOnce();});

/* ---- actions (same endpoints /glance uses) ---- */
function postReq(path,o){o=o||{};var opts={method:o.method||'POST'};
 if(o.json){opts.headers={'content-type':'application/json'};opts.body=JSON.stringify(o.json);}
 else if(o.form){opts.headers={'content-type':'application/x-www-form-urlencoded'};opts.body=formBody(o.form);}
 return api(path,opts).then(function(r){return r.json().catch(function(){return {};}).then(function(j){if(!r.ok||j.ok===false)throw new Error(j.error||('HTTP '+r.status));return j;});});}
function doWake(chat,pad){
 var pre=(G().guard_mode_engaged||modeInfo().k==='guard')?postReq('/guard/exit'):Promise.resolve();
 return pre.then(function(){return postReq('/wake',{form:{conversation:chat,reason:'workspace',pad_view:pad}});});
}
function saveVoice(){
 var body={};
 document.querySelectorAll('[data-vf]').forEach(function(sel){body[sel.dataset.vf]=sel.value;});
 var level=D.voiceLevel;var ident=(D.voiceLevel==='default')?'default':(D.voiceIdentifier||'');
 return postReq('/voice_profiles/'+level+'/'+encodeURIComponent(ident),{method:'PUT',json:body});
}
function deleteVoice(){
 var level=D.voiceLevel;var ident=(D.voiceLevel==='default')?'default':(D.voiceIdentifier||'');
 return postReq('/voice_profiles/'+level+'/'+encodeURIComponent(ident),{method:'DELETE'});
}
function runCmd(cmd){
 var p,msg;
 switch(cmd){
  case 'mode:sleep':p=postReq('/sleep',{form:{reason:'workspace'}});msg='Sleep requested';break;
  case 'mode:rest':p=postReq('/statue_rest',{form:{reason:'workspace'}});msg='Rest requested';break;
  case 'mode:chat':p=doWake(true,'chat');msg='Chat requested';break;
  case 'mode:statue':p=doWake(false,'statue');msg='Statue requested';break;
  case 'mode:animated':p=doWake(false,'animated');msg='Animated requested';break;
  case 'mode:guard':p=postReq('/guard/enter');msg='Guard requested';break;
  case 'tog:chat':p=postReq('/control/conversation',{json:{enabled:!D.chatOn}});msg='Chat '+(!D.chatOn?'allowed':'disallowed');break;
  case 'tog:webcam':p=postReq('/camera/stream',{json:{enabled:!(D.cam&&D.cam.enabled)}});msg='Webcam stream '+(!(D.cam&&D.cam.enabled)?'on':'off');break;
  case 'tog:listen':p=postReq('/listening',{json:{enabled:!D.listening}});msg='Wake words '+(!D.listening?'on':'off');break;
  case 'tog:sfx':p=postReq('/primitives/animation_audio',{method:'PUT',json:{enabled:!D.sfx}});msg='Sound FX '+(!D.sfx?'on':'off');break;
  case 'tog:obj':p=postReq('/config/guard_express',{method:'PUT',json:{enabled:!D.obj}});msg='Objects '+(!D.obj?'on':'off');break;
  case 'head:reset':p=postReq('/control/reset_head');msg='Head reset requested';break;
  case 'head:stand':p=postReq('/control/stand_up_straight');msg='Stand straight requested';break;
  case 'rt:arm':p=postReq('/realtime/arm');msg='OpenAI test armed: say “hey mycroft”';break;
  case 'rt:disarm':p=postReq('/realtime/disarm');msg='OpenAI test cancelled';break;
  case 'estop':p=postReq('/control/terminate_motors');msg='E-stop requested';break;
  case 'reenable':p=postReq('/control/enable_motors');msg='Re-enable requested';break;
  case 'voice:save':p=saveVoice();msg='Voice profile saved';break;
  case 'voice:delete':p=deleteVoice();msg='Voice profile reset';break;
  default:return;
 }
 if(D.busy[cmd])return;D.busy[cmd]=1;paintAll();
 p.then(function(){toast(msg);}).catch(function(e){toast((cmd==='estop'?'E-STOP FAILED: ':'Failed: ')+(e&&e.message||e));})
  .then(function(){delete D.busy[cmd];setTimeout(pollOnce,600);paintAll();});
}

/* ---- pane management ---- */
function chipTap(id){
 if(CLS==='desktop'||CLS==='ultrawide'){var st=chipState(id);S.closed=S.closed.filter(function(x){return x!==id;});S.min=S.min.filter(function(x){return x!==id;});S.max=(S.max===id&&st==='open')?null:S.max;if(st==='open')S.closed.push(id);commit();}
 else if(CLS==='laptop'){
  if(id==='score'||VIS.indexOf(id)>=0)return;
  var sl=(S.slots&&S.preset==='everything')?S.slots.slice():['talk','state','cam'];
  if(sl.indexOf(id)<0){sl=[sl[0],sl[1],id];}S.slots=sl;S.preset='everything';S.closed=[];S.min=[];commit();}
 else if(CLS==='tablet-portrait'){if(id==='score')S.dock=(S.dock==='collapsed')?'open':'collapsed';else{S.p1=id;S.preset='custom';}commit();}
 else if(CLS==='tablet-landscape'){if(id!=='score'){if(S.preset==='focus'){S.p1=id;}else{if(S.p1===id){S.p1=S.p2;}S.p2=id;S.preset='custom';}commit();}else{S.dock=(S.dock==='collapsed')?'open':'collapsed';commit();}}
}
function setPreset(k){
 if(!PRESET_NAMES[k])return;
 if(!presetAvailable(k))return;
 S.preset=k;S.closed=[];S.min=[];S.max=null;S.menu=null;S.slots=null;
 if(CLS==='tablet-portrait'){S.p1=ONE_PANE[k];S.dock=(k==='focus')?'collapsed':'open';}
 else if(CLS==='tablet-landscape'){var t=TREES[CLS][k];var lv=leaves(t).filter(function(x){return x!=='score';});S.p1=lv[0]||'talk';S.p2=lv[1]||'state';S.dock=(k==='focus')?'collapsed':'open';}
 else if(CLS==='phone'){S.tab=ONE_PANE[k]==='state'?'state':ONE_PANE[k];S.more=null;}
 commit();
}
document.addEventListener('change',function(ev){
 var select=ev.target.closest('[data-rover-costume]');
 if(select&&ROVER_COSTUMES.some(function(entry){return entry[0]===select.value;})){
  lsSet(ROVER_COSTUME_KEY,select.value);
 }
});
document.addEventListener('click',function(ev){
 var t=ev.target;
 if(t.closest('[data-theme-toggle]')){var r=document.documentElement;var nt=r.getAttribute('data-theme')==='light'?'dark':'light';r.setAttribute('data-theme',nt);lsSet('reachy.ws.theme',nt);render();return;}
 var mb=t.closest('[data-menu]');if(mb){var m=mb.dataset.menu;S.menu=(S.menu===m)?null:m;render();return;}
 var pr=t.closest('[data-preset]');if(pr){setPreset(pr.dataset.preset);return;}
 var ap=t.closest('[data-addpane]');if(ap){var id0=ap.dataset.addpane;S.closed=S.closed.filter(function(x){return x!==id0;});S.min=S.min.filter(function(x){return x!==id0;});S.menu=null;
   if(CLS==='laptop'||CLS==='tablet-landscape'||CLS==='tablet-portrait'){chipTap(id0);}else commit();return;}
 if(S.menu&&!t.closest('.menu')){S.menu=null;render();return;}
 var act=t.closest('[data-act]');
 if(act){var pid=act.closest('.pane').dataset.p;var a=act.dataset.act;
   if(a==='close'){if(S.closed.indexOf(pid)<0)S.closed.push(pid);if(S.max===pid)S.max=null;}
   else if(a==='min'){if(S.min.indexOf(pid)<0)S.min.push(pid);if(S.max===pid)S.max=null;}
   else if(a==='max'){S.max=(S.max===pid)?null:pid;}
   commit();return;}
 var chip=t.closest('[data-chip]');
 if(chip){if(chip._lp){chip._lp=false;return;}chipTap(chip.dataset.chip);return;}
 var tab=t.closest('[data-tab]');if(tab){if(S.tab===tab.dataset.tab&&tab.dataset.tab==='more')S.more=null;S.tab=tab.dataset.tab;S.more=S.tab==='more'?S.more:null;commit();return;}
 var mc=t.closest('[data-more]');if(mc){S.more=mc.dataset.more;commit();return;}
 if(t.closest('[data-back]')){S.more=null;commit();return;}
 var fol=t.closest('[data-follow]');if(fol){var h=document.querySelector('.score-host');if(h&&h._follow)h._follow();return;}
 var dd=t.closest('[data-do]');if(dd){var c=dd.dataset.do;if(c==='cam:view'){camToggle();return;}if(c==='cam:dash'){D.camDashOpen=!D.camDashOpen;paintCam();return;}runCmd(c);return;}
});
document.addEventListener('keydown',function(e){
 if(e.key==='Escape'){var had=S.max||S.menu;S.max=null;S.menu=null;if(had)render();return;}
 if((e.key==='Enter'||e.key===' ')&&e.target&&e.target.classList&&e.target.classList.contains('mi')){e.preventDefault();e.target.click();return;}
 if(!e.altKey)return;var m=/^Digit([1-7])$/.exec(e.code);if(!m)return;var n=+m[1];e.preventDefault();
 if(e.shiftKey&&n<=4){setPreset(PRESET_KEYS[n-1]);return;}
 if(e.shiftKey)return;
 if(CLS==='phone'){var tabs=['talk','state','score','ctl','more'];if(n<=5){S.tab=tabs[n-1];S.more=null;commit();}return;}
 chipTap(ORDER[n-1]);
});
/* splitter drag + keyboard; persisted per device class, preset and visible panes */
function splitFlex(sp){var a=sp.previousElementSibling,b=sp.nextElementSibling;return [a,b];}
function persistSplit(a,b){if(a.dataset.path)S.sizes[sizeKey(a.dataset.path)]=a.style.flex;if(b.dataset.path)S.sizes[sizeKey(b.dataset.path)]=b.style.flex;saveLayout();}
document.addEventListener('pointerdown',function(e){
 var sp=e.target.closest('.split');if(!sp)return;e.preventDefault();
 var a=sp.previousElementSibling,b=sp.nextElementSibling;if(!a||!b)return;
 var horiz=sp.classList.contains('v');
 var sz=function(x){var r=x.getBoundingClientRect();return horiz?r.width:r.height;};
 var sa=sz(a),sb=sz(b),tot=sa+sb;var start=horiz?e.clientX:e.clientY;
 var fixedA=parseFloat(a.style.flexGrow)===0,fixedB=parseFloat(b.style.flexGrow)===0;
 var ga=parseFloat(a.style.flexGrow)||1,gb=parseFloat(b.style.flexGrow)||1;
 sp.classList.add('drag');
 function mv(ev){var d=(horiz?ev.clientX:ev.clientY)-start;var na=Math.max(90,Math.min(tot-90,sa+d));var nb=tot-na;
   if(fixedA&&!fixedB){a.style.flex='0 0 '+na+'px';}
   else if(fixedB&&!fixedA){b.style.flex='0 0 '+nb+'px';}
   else if(!fixedA&&!fixedB){var gt=ga+gb;a.style.flex=(gt*na/tot)+' 1 0';b.style.flex=(gt*nb/tot)+' 1 0';}}
 function up(){sp.classList.remove('drag');removeEventListener('pointermove',mv);removeEventListener('pointerup',up);persistSplit(a,b);}
 addEventListener('pointermove',mv);addEventListener('pointerup',up);
});
document.addEventListener('keydown',function(e){
 var sp=e.target&&e.target.classList&&e.target.classList.contains('split')?e.target:null;if(!sp)return;
 var horiz=sp.classList.contains('v');var k=e.key;var dir=horiz?(k==='ArrowLeft'?-1:(k==='ArrowRight'?1:0)):(k==='ArrowUp'?-1:(k==='ArrowDown'?1:0));if(!dir)return;e.preventDefault();
 var a=sp.previousElementSibling,b=sp.nextElementSibling;if(!a||!b)return;
 var ra=a.getBoundingClientRect(),rb=b.getBoundingClientRect();var sa=horiz?ra.width:ra.height,sb=horiz?rb.width:rb.height;var tot=sa+sb;var na=Math.max(90,Math.min(tot-90,sa+dir*24));var nb=tot-na;
 var fa=parseFloat(a.style.flexGrow)===0,fb=parseFloat(b.style.flexGrow)===0;var ga=parseFloat(a.style.flexGrow)||1,gb=parseFloat(b.style.flexGrow)||1;
 if(fa&&!fb)a.style.flex='0 0 '+na+'px';else if(fb&&!fa)b.style.flex='0 0 '+nb+'px';else if(!fa&&!fb){var gt=ga+gb;a.style.flex=(gt*na/tot)+' 1 0';b.style.flex=(gt*nb/tot)+' 1 0';}
 persistSplit(a,b);
});
/* drag a pane header grip onto another pane to swap places (desktop, ultrawide) */
document.addEventListener('pointerdown',function(e){
 var g=e.target.closest('.grip');if(!g)return;var src=g.closest('.pane');if(!src)return;e.preventDefault();
 var over=null;src.classList.add('dragging');
 function target(ev){var el=document.elementFromPoint(ev.clientX,ev.clientY);var p=el&&el.closest?el.closest('.pane'):null;return (p&&p!==src&&p.dataset.p!=='score')?p:null;}
 function mv(ev){var p=target(ev);if(over&&over!==p)over.classList.remove('dropt');over=p;if(p)p.classList.add('dropt');}
 function up(ev){removeEventListener('pointermove',mv);removeEventListener('pointerup',up);src.classList.remove('dragging');var p=target(ev);if(over)over.classList.remove('dropt');
  if(p){var a=src.dataset.slot,b=p.dataset.slot;var ka=S.preset+'|'+a,kb=S.preset+'|'+b;var da=S.perm[ka]||a,db=S.perm[kb]||b;S.perm[ka]=db;S.perm[kb]=da;commit();}}
 addEventListener('pointermove',mv);addEventListener('pointerup',up);
});
/* tablet landscape rail: long-press replaces pane 1, tap replaces pane 2 */
document.addEventListener('pointerdown',function(e){
 var chip=e.target.closest('.rail [data-chip]');if(!chip||CLS!=='tablet-landscape')return;var id=chip.dataset.chip;if(id==='score')return;
 chip._lp=false;var tm=setTimeout(function(){chip._lp=true;if(S.p2===id)S.p2=S.p1;S.p1=id;commit();},550);
 function end(){clearTimeout(tm);removeEventListener('pointerup',end);removeEventListener('pointercancel',end);}
 addEventListener('pointerup',end);addEventListener('pointercancel',end);
});
/* phone swipe: left/right between the five tabs (mostly-horizontal drags only).
   Real touch: the browser turns a drag into a pan and cancels pointer events, so touch uses
   touchstart/touchend (the pane is touch-action:pan-y, so horizontal drags reach us) and
   the pointer path is kept for mouse only. */
(function(){var x0=null,y0=null,t0=0;
 function begin(t,el){var p=el.closest&&el.closest('.phone-pane');var sc=el.closest&&el.closest('.score-scroll,input,textarea,select');x0=(p&&!sc)?t.clientX:null;y0=t.clientY;t0=Date.now();}
 function finish(cx,cy){if(x0===null||CLS!=='phone'){x0=null;return;}var d=cx-x0,dy=cy-y0;x0=null;if(Math.abs(d)<60||Math.abs(d)<Math.abs(dy)*1.5)return;var i=PH_TABS.indexOf(S.tab)+(d<0?1:-1);if(i<0||i>=PH_TABS.length)return;S.tab=PH_TABS[i];S.more=null;commit();}
 document.addEventListener('touchstart',function(e){
  x0=null;phoneSwipeTarget=null;
  if(CLS!=='phone'||e.touches.length!==1)return;
  begin(e.touches[0],e.target);
  if(x0!==null)phoneSwipeTarget=e.target;
 },{passive:true});
 document.addEventListener('touchend',function(e){
  phoneSwipeTarget=null;
  var t=e.changedTouches&&e.changedTouches[0];if(t)finish(t.clientX,t.clientY);else x0=null;
 },{passive:true});
 document.addEventListener('touchcancel',function(){x0=null;phoneSwipeTarget=null;},{passive:true});
 document.addEventListener('pointerdown',function(e){if(e.pointerType!=='mouse')return;begin(e,e.target);});
 document.addEventListener('pointerup',function(e){if(e.pointerType!=='mouse')return;finish(e.clientX,e.clientY);});})();
/* resize / rotate across a breakpoint loads that class's own layout */
(function(){var t=null;addEventListener('resize',function(){clearTimeout(t);t=setTimeout(function(){if(FORCED)return;var n=detectCls();if(n!==CLS){saveLayout();CLS=n;loadLayout();render();}},120);});})();
window.WS={detectCls:detectCls,state:function(){return {cls:CLS,preset:S.preset,vis:VIS.slice(),closed:S.closed.slice(),min:S.min.slice(),tab:S.tab,key:lsKey()};},setPreset:setPreset};
window.addEventListener('DOMContentLoaded',function(){render();startPolling();});
