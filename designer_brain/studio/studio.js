/* SPDX-License-Identifier: MPL-2.0
 * This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */
"use strict";
const $=s=>document.querySelector(s), root=$("#root"), statusBox=$("#status");
const mode=document.body.dataset.mode, guest=mode==="review", csrf=$("meta[name=csrf]").content;
let ticket=location.hash.slice(1), scope={}, data, pages=[], chosen=0, prior=0, image, point, epoch=0, url, offset=0, compare=false;
if(ticket&&!guest)history.replaceState(null,"",location.pathname);
if(guest||mode==="studio")window.addEventListener("hashchange",()=>location.reload());
function say(s=""){statusBox.textContent=s}
function el(tag,text,cls){let e=document.createElement(tag);if(text!=null)e.textContent=text;if(cls)e.className=cls;return e}
function box(...nodes){const b=el("div",null,"bar");b.append(...nodes);return b}
function link(caption,to){let a=el("a",caption);a.href=to;return a}
function showError(e){say(e.message||"Could not complete that action. Try again.");statusBox.scrollIntoView({block:"nearest"})}
function btn(text,fn,cls){let b=el("button",text,cls);b.onclick=async()=>{b.disabled=true;try{await fn()}catch(e){showError(e)}finally{b.disabled=false}};return b}
function details(title,...kids){let d=el("details");d.append(el("summary",title),...kids);return d}
function select(title,items,value,fn){
 let s=el("select");s.setAttribute("aria-label",title);
 for(const [v,n] of items)s.add(new Option(n,v));s.value=value;
 s.onchange=()=>Promise.resolve(fn(s.value)).catch(showError);return s
}
async function call(op,params={}){
 let r=await fetch(guest?"/review/actions":"/studio/actions",{method:"POST",credentials:guest?"omit":"same-origin",
 headers:{"Content-Type":"application/json","X-CSRF-Token":csrf},body:JSON.stringify({op,...scope,...params,...(guest?{ticket}:{})})});
 if(!r.ok)throw Error(r.status===409?"This project changed. Reopen it before saving.":r.status===429?"Too many requests. Try again in a minute.":guest?"Review unavailable. Check that your link is current.":"Cannot complete the action. Check access, file format or connection.");
 return r.json()
}
async function catalog(brand="",start=0){
 scope={};epoch++;say("Loading…");
 let res=await call(brand?"projects":"brands",{brand,offset:start});
 let list=el("div",null,"decks");root.replaceChildren(el("h1",brand?"Select a project":"Your design memory"),list);
 if(brand)root.prepend(btn("← Brands",()=>catalog()));
 for(const x of res.items){
   const card=el("article"), kind=x.workspace_kind;
   const label=brand?"PROJECT":kind==="test"?"TEST":kind?"WORKSPACE":"BRAND";
   card.append(el("small",label),el("h3",x.title));
   if(!brand&&kind==="excluded")card.append(el("p","You can reopen these projects. They won’t shape your design preferences."));
   if(!brand&&kind==="personal")card.append(el("p","Your projects outside client brands. Each project keeps its own preferences and permissions."));
   card.append(btn(brand?"Open project ↗":"View projects →",()=>brand?openProject({project:x.id}):catalog(x.id)));
   list.append(card)
 }
 if(!res.items.length)list.append(el("p",brand?"No projects on this page.":"Start a design in a connected app. Your first saved project will appear here."));
 if(start)root.append(btn("Previous",()=>catalog(brand,start-20)));
 if(res.items.length===20)root.append(btn("More",()=>catalog(brand,start+20)));
 if(!brand){
   const shared=await call("shared");
   for(const s of shared.items)root.append(box(btn("Shared project · "+s.title,()=>openProject({project:s.project,grant:s.id}))));
 }
 say()
}
function download(object,name){
 let a=link("Download",URL.createObjectURL(new Blob([JSON.stringify(object,null,2)],{type:"application/json"})));a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),2000)
}
function systemPanel(){
 const s=structuredClone(data.system), list=el("div"), issues=el("div"), tree=el("div");
 const name=el("input");name.placeholder="Name, e.g. Body";name.maxLength=72;
 const kind=select("Property",[["dimension","Size (px)"],["color","Fill"],["number","Line height"],["fontFamily","Font family"]],"dimension",v=>{value.type=v==="color"?"color":v==="fontFamily"?"text":"number"});
 const value=el("input");value.type="number";value.placeholder="Value";value.step="any";
 const flatten=(t,path="")=>Object.entries(t).flatMap(([k,x])=>x.$type?[[path+k,x]]:flatten(x,path+k+"."));
 const render=()=>{
   list.replaceChildren();tree.replaceChildren();
   const options=flatten(s.tokens);
   for(let [k,x] of options){
     let v=x.$value;
     const label=x.$type==="color"?"#"+v.components.map(c=>Math.round(c*255).toString(16).padStart(2,"0")).join(""):x.$type==="dimension"?v.value+" px":v;
     const b=btn(k+" · "+label,()=>{name.value=k;kind.value=x.$type;kind.onchange();value.value=x.$type==="dimension"?v.value:label});
     if(x.$type==="color")b.style.borderLeft="16px solid "+label;
     list.append(b)
   }
   for(let n of s.nodes){
     const row=details(n.name+" · "+n.kind);
     row.ontoggle=()=>{
       if(!row.open||row.childNodes.length>1)return;
       for(let [field,current] of Object.entries(n.properties)){
         let type={fill:"color",fontSize:"dimension",lineHeight:"number",fontFamily:"fontFamily",width:"dimension",height:"dimension"}[field];
         if(!type)continue;
         row.append(box(el("span",field+" · "+current),select(field,[["","Unbound"],...options.filter(x=>x[1].$type===type).map(x=>[x[0],x[0]])],n.bindings[field]||"",v=>{if(v)n.bindings[field]=v;else delete n.bindings[field]})))
       }
       row.append(btn("Save as component",()=>{let key=prompt("Component name");if(key&&/^[a-zA-Z][\w-]{0,70}$/.test(key)){s.components[key]=n.id;say("Save the system to store this component.")}}))
     };tree.append(row)
   }
 };
 render();
 const add=btn("Set value",()=>{
   if(!/^[A-Za-z][\w-]*(\.[A-Za-z][\w-]*)*$/.test(name.value)||!value.value)throw Error("Enter a token name and value.");
   let t=s.tokens,parts=name.value.split("."),last=parts.pop();
   for(let k of parts){if(!Object.hasOwn(t,k))t[k]={};t=t[k];if(t.$type)throw Error("Use a group name.")}
   let v=value.value;
   t[last]={$type:kind.value,$value:kind.value==="color"?{colorSpace:"srgb",components:v.slice(1).match(/../g).map(h=>parseInt(h,16)/255)}:kind.value==="dimension"?{unit:"px",value:+v}:kind.value==="number"?+v:v};
   render();say("Unsaved changes. Save to check the design.")
 });
 const save=async system=>{
   let result=await call("save",{rev:data.rev,system});Object.assign(data,{system,rev:result.rev,changes:result.changes});
   let refreshed=systemPanel();refreshed.open=true;panel.replaceWith(refreshed);say("Saved · "+result.changes.length+" differences.")
 };
 const upload=el("input");upload.type="file";upload.accept=".json";
 const panel=details("Design system · "+data.changes.length+" differences",el("p","Set values, bind layers and check for changes."),list,box(name,kind,value,add),tree,box(btn("Save & check",()=>save(s),"primary"),btn("Export system",()=>download(data.system,"idemind.json")),btn("Export tokens",()=>download(data.system.tokens,"tokens.json"))),issues);
 for(let change of data.changes.slice(0,30))issues.append(el("p",s.nodes.find(n=>n.id===change.node).name+" · "+change.field+" · "+change.actual+" → "+change.expected));
 for(let k of Object.keys(s.components))panel.append(btn("Export "+k,async()=>download(await call("component",{name:k}),k+".json")));
 panel.append(el("p","Import a Penpot selection or token file. This replaces the current project system."),upload,btn("Import & check",async()=>{
   let file=upload.files[0];if(!file||file.size>150000)throw Error("Select a JSON file under 150 KB.");
   let obj=JSON.parse(await file.text());if(!obj.nodes)obj={...s,tokens:obj};
   if(confirm("Replace this project’s saved system?"))await save(obj)
 }));
 return panel
}
function sharePanel(){
 let selected=new Set(),out=el("div");
 const panel=details("Share & invite",el("p","Anyone with the review link can view and comment on the checked pages for 7 days. Decisions are recorded as link responses."));
 pages.forEach((p,i)=>{let l=el("label",null,"pick"),b=el("input");b.type="checkbox";b.checked=selected.has(i);b.onchange=()=>b.checked?selected.add(i):selected.delete(i);l.append(b,p.label);panel.append(l)});
 async function issue(role){
   if(role==="review"&&(!selected.size||selected.size>6))throw Error("Select one to six pages to share.");
   let r=await call("issue",{role,pages:[...selected].map(i=>pages[i].ref)});
   let input=el("input");input.readOnly=true;input.value=location.origin+(role==="member"?"/studio#":"/review#")+r.ticket;
   out.replaceChildren(input,btn("Copy private link",async()=>{input.select();await navigator.clipboard.writeText(input.value);say("Copied")}),btn("Refresh access list",()=>openProject(scope,offset)));
   input.select()
 }
 panel.append(btn("Create review link",()=>issue("review")),el("p","Team invitations give the first signed-in recipient 30 days of access to all project previews, comments and design system edits, including future versions."),btn("Invite teammate",()=>issue("member")),out);
 for(const g of data.links)panel.append(box(el("span",g.role+" · "+(g.joined?"joined · ":"")+new Date(g.expiry*1000).toLocaleDateString()),btn("Revoke",async()=>{await call("revoke",{id:g.id});await openProject(scope,offset)})));
 return panel
}

async function pixels(ref){
 const p=await call("image",{ref});
 const raw=Uint8Array.from(atob(p.bytes),c=>c.charCodeAt(0));
 const hash=Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",raw)),v=>v.toString(16).padStart(2,"0")).join("");
 if(hash!==p.sha||ref.id!==p.ref.id||ref.page!==p.ref.page)throw Error("Verification failed");
 const img=new Image(),src=URL.createObjectURL(new Blob([raw],{type:p.mime}));
 img.alt="Saved design preview";img.src=src;
 try{await img.decode()}finally{URL.revokeObjectURL(src)}
 return {img,sha:p.sha}
}
function diff(a,b){
 const w=a.naturalWidth,h=a.naturalHeight;
 if(w!==b.naturalWidth||h!==b.naturalHeight)throw Error("Different page sizes. Compare versions individually.");
 const c=el("canvas");c.width=w;c.height=h;
 const g=c.getContext("2d",{willReadFrequently:true});
 function capture(img){g.clearRect(0,0,w,h);g.drawImage(img,0,0);return g.getImageData(0,0,w,h)}
 const ia=capture(a),x=ia.data,y=capture(b).data;
 let count=0;
 for(let i=0;i<x.length;i+=4){
   if(x[i]!==y[i]||x[i+1]!==y[i+1]||x[i+2]!==y[i+2]||x[i+3]!==y[i+3]){x[i]=219;x[i+1]=255;x[i+2]=38;x[i+3]=255;count++}
   else x[i+3]=Math.round(x[i+3]*.38)
 }
 g.putImageData(ia,0,0);return {canvas:c,count}
}
async function openProject(target,start=0){
 const version=++epoch;root.replaceChildren();scope=target;offset=start;say("Loading…");
 const value=await call("open",{offset:start});
 if(version!==epoch)return;
 data=value;chosen=0;prior=1;compare=false;
 pages=guest?data.pages.map((p,i)=>({ref:p,label:"Option "+(i+1)})):data.items.flatMap(x=>x.coverage.stored_page_indices.map(page=>({label:x.title+" · "+x.sequence+" / p."+page,ref:{id:x.id,page}})));
 const title=el("h1",guest?"Review designs":data.title),stage=el("div",null,"stage"),side=el("aside",null,"side"),layout=el("div",null,"grid");
 const top=box(),comments=el("div"),tools=el("div");
 layout.append(stage,side);root.replaceChildren(title,top,layout);side.append(comments,tools);
 if(!guest){
   let coverage=details("Preview status");
   for(const r of data.items){
     const c=r.coverage,num=c.stored_page_indices.length;
     const label=el("p",r.title+" · "+(num?num+" / "+(c.declared_page_count||"?")+" stored":"Preview missing · Save from the original app"));
     coverage.append(label);
     if(num){
       const ready=new Set(),projectScope={...scope};
       const check=btn("Verify saved pages",async()=>{
         try{
           for(const page of c.stored_page_indices){
             if(ready.has(page))continue;
             if(!label.isConnected||scope.project!==projectScope.project||scope.grant!==projectScope.grant)return;
             label.textContent=r.title+" · Checking page "+page;
             await pixels({id:r.id,page});ready.add(page)
           }
           label.textContent=r.title+" · "+ready.size+" verified"+(c.state==="full"?" of "+c.declared_page_count:" · Incomplete or undeclared page count");
           check.remove()
         }catch(e){label.textContent=r.title+" · "+ready.size+" verified · "+(navigator.onLine?"Verification interrupted":"Waiting for connection");check.textContent="Retry remaining pages";throw e}
       });coverage.append(check)
     }
   }
   tools.append(coverage,systemPanel());
   if(data.role==="owner")tools.append(sharePanel());
   if(offset)top.append(btn("← Newer",()=>openProject(scope,offset-12)));
   if(data.next!=null)top.append(btn("Older →",()=>openProject(scope,data.next)));
   top.append(btn("Refresh",()=>openProject(scope,offset)))
 }
 if(!pages.length){stage.append(el("p","No stored pages in this set. Check preview status."));say();return}
 const opts=pages.map((p,i)=>[i,p.label]);
 const picker=select("Design",opts,0,i=>{chosen=+i;compare=false;return draw()});
 const compareWith=select("Compare with",opts,prior,i=>{prior=+i;compare=true;return draw()});
 const toggle=btn("Compare",()=>{compare=!compare;if(compare&&prior===chosen)prior=(chosen+1)%pages.length;return draw()});
 top.prepend(picker);
 if(pages.length>1)top.append(toggle,compareWith);
 const retry=btn("Retry",()=>draw());
 async function draw(){
   const n=++epoch;point=null;image=null;
   stage.replaceChildren(el("p","Verifying saved preview…"));comments.replaceChildren();say("Syncing…");
   compareWith.hidden=!compare;compareWith.value=prior;toggle.textContent=compare?"Back to preview":"Compare";
   try{
     const ref=pages[chosen].ref,p=await pixels(ref);
     if(n!==epoch)return;
     if(compare){
       const q=await pixels(pages[prior].ref);
       if(n!==epoch)return;
       const result=diff(p.img,q.img),frame=el("div",null,"frame");
       frame.append(result.canvas);stage.replaceChildren(frame);comments.append(el("h3","Visual changes"),el("p","Lime highlights changed pixels in the saved previews. Compression can also cause differences."));
       say(result.count.toLocaleString()+" changed pixels");return
     }
     image=p;const frame=el("div",null,"frame");frame.append(p.img);stage.replaceChildren(frame);
     const note=el("textarea");note.placeholder="What should change?";note.maxLength=600;
     const pin=(x,y,text,cls="")=>{let dot=el("span",text,"dot "+cls);dot.style.left=x*100+"%";dot.style.top=y*100+"%";frame.append(dot)};
     function place(x,y){point={x,y};frame.querySelector(".new")?.remove();pin(x,y,"+","new");note.focus({preventScroll:true})}
     p.img.onclick=e=>{const rect=p.img.getBoundingClientRect();place((e.clientX-rect.left)/rect.width,(e.clientY-rect.top)/rect.height)};
     async function respond(kind){
       if(n!==epoch)return;
       if(kind==="comment"&&(!point||!note.value.trim()))throw Error("Place a pin and enter a comment.");
       if(kind==="approval"&&!confirm("Record your choice of "+pages[chosen].label+" for this review?"))return;
       await call("respond",{ref,sha:p.sha,kind,note:note.value.trim(),...point});
       if(n!==epoch)return;
       if(!guest){data.notes=(await call("open",{offset})).notes;await draw()}
       else {note.value="";point=null;frame.querySelector(".new")?.remove()}
       say(kind==="approval"?"Choice recorded · "+pages[chosen].label:"Comment saved")
     }
     comments.append(el("h3","Feedback"),el("p","Select a point on the design, then add a comment."),note,box(btn("Center pin",()=>place(.5,.5)),btn("Post comment",()=>respond("comment"),"primary")));
     if(guest)comments.append(btn("Approve this option",()=>respond("approval")));
     else for(const [i,r] of data.notes.filter(r=>r.item.id===ref.id&&r.item.page===ref.page&&r.item.sha===p.sha).entries()){
       let row=el("div",null,"row");
       if(r.kind==="approval")row.append(el("p",r.closed?"Earlier choice":"Chosen via review link"));
       else {
         if(!r.closed)pin(r.x,r.y,i+1);
         row.append(el("p",(i+1)+" · "+r.note),btn(r.closed?"Reopen":"Resolve",async()=>{await call("resolve",{id:r.id,closed:!r.closed});r.closed=!r.closed;await draw()}))
       }
       comments.append(row)
     }
     say("Verified preview · "+p.img.naturalWidth+" × "+p.img.naturalHeight)
   }catch(e){if(n===epoch){say(navigator.onLine?"Could not verify this preview.":"Waiting for connection");stage.replaceChildren(el("p",e.message),retry)}}
 }
 await draw()
}
async function start(){
 const nav=$("#nav");
 if(mode==="studio"&&!csrf){
   if(ticket)sessionStorage.setItem("im-return",JSON.stringify([Date.now(),ticket]));
   location.replace("/account/login?view=studio");return
 }
 if(!guest){
   const saved=JSON.parse(sessionStorage.getItem("im-return")||"null");
   sessionStorage.removeItem("im-return");
   if(!ticket&&saved&&Date.now()-saved[0]<600000)ticket=saved[1]
 }
 if(guest){nav.append(el("small","Private review"));return openProject({})}
 nav.append(link("Studio","/studio"),link("Account","/account"));
 if(ticket){say();root.append(el("h1","Join a project"),btn("Accept invitation",async()=>openProject(await call("accept",{ticket})),"primary"));return}
 await catalog()
}
start().catch(showError)
