"""Standalone LitRes checklist with browser drafts and portable decision downloads."""
import json


def render_review(rows, scope):
    # Escape script delimiters even though all candidate content is rendered as text.
    data = json.dumps({'rows': rows, 'scope': scope}, ensure_ascii=True).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    return HTML.replace('__REVIEW_DATA__', data)


HTML = '''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>LitRes candidate review</title>
<style>
body{font:16px/1.5 system-ui,sans-serif;color:#17212b;background:#f5f7fa;margin:0;padding:24px}
main{max-width:1100px;margin:auto;padding-bottom:90px}
ul{list-style:none;padding:0;margin:0;background:white}
li{display:flex;gap:16px;align-items:flex-start;padding:16px;border-bottom:1px solid #dfe5ec}
input[type=checkbox]{width:22px;height:22px;margin:2px 0 0;cursor:pointer;flex-shrink:0}
small{display:block;color:#526174}a{color:#1454a5}
.controls{position:fixed;bottom:16px;right:24px;display:flex;gap:12px;align-items:center;background:#f5f7fa;padding:8px;border-radius:8px;max-width:calc(100% - 48px)}
button{font:inherit;padding:8px 14px;border:0;border-radius:6px;background:#145fc7;color:white;cursor:pointer;white-space:nowrap}
#notice:empty{display:none}#notice{font-size:14px;max-width:400px}
@media(max-width:700px){body{padding:10px}li{padding:12px}.controls{right:10px;bottom:10px;max-width:calc(100% - 20px)}}
</style></head><body><main>
<ul id="books" aria-label="Books to review"></ul>
<div class="controls"><span id="notice" role="status"></span><button id="save" type="button">Save decisions</button></div>
</main><script id="review-data" type="application/json">__REVIEW_DATA__</script>
<script>
'use strict';
const data=JSON.parse(document.getElementById('review-data').textContent);
const storageKey='litres-review-v1:'+data.scope;
const statuses=['candidate','accepted','rejected','maybe'];
const notice=document.getElementById('notice');
let drafts={},storageAvailable=true;
try {const saved=JSON.parse(localStorage.getItem(storageKey)||'{}'); if(saved && typeof saved==='object' && !Array.isArray(saved)) drafts=saved;}
catch(e){storageAvailable=false;notice.textContent='Browser draft storage is unavailable. Use Save decisions before closing this page.';}
const rows=data.rows.map(row=>{
 const draft=drafts[row.id];
 const savedStatus=draft && statuses.includes(draft.status) && (draft.base===row.status || draft.status===row.status) ? draft.status : row.status;
 const status=['rejected','maybe'].includes(savedStatus)?'rejected':'accepted';
 return {...row,base:row.status,status};
});
function remember(row){
 drafts[row.id]={base:row.base,status:row.status};
 try {localStorage.setItem(storageKey,JSON.stringify(drafts)); storageAvailable=true;}
 catch(e){storageAvailable=false;}
 notice.textContent=storageAvailable ? '' : 'Browser storage unavailable. Save decisions before closing.';
}
for(const row of rows){
 const item=document.createElement('li');
 const check=document.createElement('input');check.type='checkbox';check.checked=row.status==='accepted';check.setAttribute('aria-label','Accept '+row.title);
 item.append(check);
 const info=document.createElement('div');const link=document.createElement('a');link.textContent=row.title;
 try {const url=new URL(row.url);if(url.protocol==='https:' && ['litres.ru','www.litres.ru'].includes(url.hostname)){link.href=url.href;link.target='_blank';link.rel='noopener noreferrer';}}
 catch(e){}
 info.append(link);const author=document.createElement('small');author.textContent=row.author;info.append(author);item.append(info);
 check.addEventListener('change',()=>{row.status=check.checked?'accepted':'rejected';remember(row);});
 document.getElementById('books').append(item);
}
document.getElementById('save').addEventListener('click',()=>{
 const payload={format:'litres-review-v1',scope:data.scope,decisions:rows.map(row=>({id:row.id,status:row.status}))};
 const url=URL.createObjectURL(new Blob([JSON.stringify(payload,null,2)],{type:'application/json'}));
 const link=document.createElement('a');link.href=url;link.download='candidates-review.json';document.body.append(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
 notice.textContent='Decisions downloaded. Ready to sync.';
});
</script></body></html>'''
