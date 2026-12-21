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
 if(!r.ok)throw Object.assign(Error(r.status===409?"This project changed. Reopen it before saving.":r.status===429?"Too many requests. Try again in a minute.":guest?"Review unavailable. Check that your link is current.":"Cannot complete the action. Check access, file format or connection."), {status:r.status});
 return r.json()
}
async function catalog(brand="",start=0,team=null){
 scope={};const request=++epoch;root.replaceChildren();say("Loading…");
 let res=await call(brand?"projects":"brands",{brand,offset:start});
 if(request!==epoch)return;
 let list=el("div",null,"decks");root.replaceChildren(el("h1",brand?"Select a project":team?"Choose a brand":"Your design memory"),list);
 if(team)root.prepend(box(btn("← "+team.name,()=>teamView(team.id)),el("p","Choose a project to share with your workspace.")));
 if(brand)root.prepend(btn("← Brands",()=>catalog("",0,team)));
 for(const x of res.items){
   const card=el("article"), kind=x.workspace_kind;
   const label=brand?"PROJECT":kind==="test"?"TEST":kind?"WORKSPACE":"BRAND";
   card.append(el("small",label),el("h3",x.title));
   if(!brand&&kind==="excluded")card.append(el("p","You can reopen these projects. They won’t shape your design preferences."));
   if(!brand&&kind==="personal")card.append(el("p","Your projects outside client brands. Each project keeps its own preferences and permissions."));
   if(brand&&team)card.append(btn("Add to workspace",()=>attachToTeam(team.id,team.name,x)));
   else card.append(btn(brand?"Open project ↗":"View projects →",()=>brand?openProject({project:x.id}):catalog(x.id,0,team)));
   list.append(card)
 }
 if(!res.items.length)list.append(el("p",brand?"No projects on this page.":"Start a design in a connected app. Your first saved project will appear here."));
 if(start)root.append(btn("Previous",()=>catalog(brand,start-20,team)));
 if(res.items.length===20)root.append(btn("More",()=>catalog(brand,start+20,team)));
 if(!brand&&!team){
   const shared=await call("shared");
   if(request!==epoch)return;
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
const teamRoles = [
  ["viewer", "Viewer"], ["commenter", "Commenter"], ["editor", "Editor"]
];
const roleNames = {owner:"Owner", viewer:"Viewer", commenter:"Commenter", editor:"Editor", member:"Project editor"};
const roleHelp = {
  viewer:"View previews, feedback and the design system.",
  commenter:"View project details and add comments to previews.",
  editor:"Comment, resolve feedback and change design system values."
};
const teamDate = seconds => new Date(seconds * 1000).toLocaleDateString("en-GB", {
  day:"numeric", month:"short", year:"numeric"
});
function teamInput(title, placeholder, maxLength) {
  const entry = el("input");
  entry.type = "text";
  entry.placeholder = placeholder;
  entry.maxLength = maxLength;
  entry.setAttribute("aria-label", title);
  entry.autocomplete = "off";
  return entry
}
function copyField(title, value, label) {
  const entry = teamInput(title,"",256);
  entry.readOnly = true;
  entry.value = value;
  entry.onclick = () => entry.select();
  const group = box(entry,btn(label, async () => {
    entry.select();
    try { await navigator.clipboard.writeText(value); say("Copied") }
    catch { say("Copy the selected text to share it.") }
  }));
  group.classList.add("team-copy");
  return group
}
function teamIntro(title, desc, kicker) {
  const intro = el("div",null,"team-intro");
  intro.append(el("small",kicker),el("h1",title),el("p",desc));
  return intro
}
function renderTeam(...nodes) {
  root.replaceChildren(...nodes);
  const h = root.querySelector("h1");
  h.tabIndex = -1;
  h.focus({preventScroll:true});
  window.scrollTo(0,0);
  say()
}
async function attachToTeam(id, name, project) {
  const ok = confirm("Share “"+project.title+"” with "+name+"? Everyone in the workspace can see its previews, feedback and design system, including future versions.");
  if (!ok) return;
  await call("team_attach",{workspace:id,project:project.id});
  await teamView(id)
}
async function teamDirectory(project) {
  const request = ++epoch;
  scope = {};
  root.replaceChildren();
  say("Loading workspaces…");
  const res = await call("teams");
  if (request !== epoch) return;
  const home = btn("← Studio", () => catalog());
  const intro = project
    ? teamIntro("Choose a workspace","Add “"+project.title+"” to one workspace you own. You can remove it at any time.","Project access")
    : teamIntro("Team workspaces","Group the projects you work on together. Your other projects stay private.","Studio");
  const cards = el("div",null,"team-cards");
  const groups = res.items.filter(s => !project || s.role==="owner");
  for (const s of groups) {
    const card = el("article",null,"team-card");
    card.append(el("small",roleNames[s.role],"team-role"),el("h2",s.name),
      el("p",s.count+" project"+(s.count===1?"":"s")+(s.expiry?" · Until "+teamDate(s.expiry):"")),
      project? btn("Add project",() => attachToTeam(s.id,s.name,project)) : btn("Open workspace ↗",() => teamView(s.id)));
    cards.append(card)
  }
  const create = el("article",null,"team-create");
  const name = teamInput("Workspace name","Workspace name",64);
  const createTeam = async () => {
    if (!name.value.trim()) throw Error("Name the workspace first.");
    const res = await call("team_create",{name:name.value.trim(),...(project?{project:project.id}:{})});
    await teamView(res.workspace)
  };
  const note = project ? "Start with this project. You’ll be the only person with team access." :
    "You choose which projects to include and who can see them.";
  create.append(el("small","Owner"),el("h2","New workspace"),el("p",note),name,
    btn(project?"Create & add project":"Create workspace",createTeam,"primary"));
  cards.append(create);
  const code = details("Your invitation code",
    el("p","If a teammate asks for your code, send it privately so only this account can accept the invitation. The code alone gives no access."),
    copyField("Your invitation code",res.recipient,"Copy code"));
  if (project) renderTeam(btn("← Back to project",()=>openProject({project:project.id})),intro,cards);
  else renderTeam(home,intro,cards,code)
}
function teamInvite(space, refreshMembers) {
  const panel = el("section",null,"team-invite");
  const label = teamInput("Name for this invitation","Name for your access list",54);
  const recipient = teamInput("Recipient code (optional)","Their invitation code",32);
  const hint = el("p",roleHelp.viewer);
  const role = select("Role for new teammate",teamRoles,"viewer",v=>{hint.textContent=roleHelp[v]});
  const out = el("div",null,"team-result");
  const secure = details("Restrict to one account",
    el("p","Ask your teammate for the code under Teams → Your invitation code. Paste it here before creating the link."),recipient);
  const issue = async () => {
    if (!label.value.trim()) throw Error("Enter a name you’ll recognize on your access list.");
    const code = recipient.value.trim().toLowerCase();
    if (code && !/^[a-f0-9]{32}$/.test(code)) throw Error("Paste the complete 32-character invitation code.");
    const teamLabel = label.value.trim();
    const tier = role.value;
    const result = await call("team_issue",{workspace:space,role:tier,label:teamLabel,recipient:code});
    const link = location.origin+"/studio#"+result.ticket;
    out.replaceChildren(el("p","Private link for "+teamLabel+" · "+roleNames[tier]+" · Until "+teamDate(result.expiry)),
      copyField("Private invitation",link,"Copy link"));
    label.value = recipient.value = "";
    role.value = "viewer";
    hint.textContent = roleHelp.viewer;
    secure.open = false;
    say("Invitation created. Share the link privately.")
    await refreshMembers()
  };
  panel.append(el("h3","Invite a teammate"),
    el("p","Access lasts 30 days and includes all current and future projects in this workspace."),
    label,role,hint,secure,el("p","Without a code, the first signed-in recipient can join."),
    btn("Create invitation",issue,"primary"),out);
  return panel
}
function teamMembers(workspace, members) {
  const list = el("div");
  list.append(el("h3","Access list"));
  if (!members.length) list.append(el("p","Only you have workspace access."));
  for (const m of members) {
    const row = el("div",null,"team-member");
    row.append(el("strong",m.label),el("p",
      (m.joined?"Joined":m.bound?"Pending · Account restricted":"Pending")+" · Until "+teamDate(m.expiry)));
    if (m.joined) {
      const save = btn("Update",async () => {
        if (!confirm("Set "+m.label+" to "+roleNames[choice.value]+" across the workspace?")) return;
        await call("team_role",{workspace,id:m.id,role:choice.value});
        await teamView(workspace)
      });
      save.hidden = true;
      const choice = select("Role for "+m.label,teamRoles,m.role,next=>{save.hidden = next===m.role});
      row.append(box(choice,save))
    } else row.append(el("span",roleNames[m.role],"team-role"));
    row.append(btn(m.joined?"Remove access":"Cancel invitation",async () => {
      if (!confirm("Remove "+m.label+" from this workspace? Separate project links stay active.")) return;
      await call("team_revoke",{workspace,id:m.id});
      await teamView(workspace)
    }));
    list.append(row)
  }
  return list
}
async function teamView(workspace) {
  const request = ++epoch;
  scope = {};
  root.replaceChildren();
  say("Opening workspace…");
  const team = await call("team_open",{workspace});
  if (request!==epoch) return;
  const mine = team.role==="owner";
  const nav = box(btn("← Workspaces",()=>teamDirectory()));
  const words = mine
    ? "All members can see the projects listed here. Only you can manage access."
    : roleHelp[team.role]+" Access ends "+teamDate(team.expiry)+".";
  const intro = teamIntro(team.name,words,roleNames[team.role]+" · Team workspace");
  const body = el("section",null,"team-grid"+(mine?"":" team-read"));
  const main = el("div",null,"team-projects");
  const tools = box(el("h2","Projects"));
  if (mine) tools.append(btn("Add a project",()=>catalog("",0,{id:workspace,name:team.name}),"primary"));
  main.append(tools);
  if (!team.projects.length) main.append(el("p",mine?"Choose a project from your library to get started.":"Your teammate hasn’t added any projects yet."));
  for (const p of team.projects) {
    const row=el("article",null,"team-project");
    row.append(el("h3",p.title),btn("Open project ↗",()=>openProject(
      mine?{project:p.id}:{project:p.id,grant:team.grant})));
    if(mine)row.append(btn("Remove",async()=>{
      if(!confirm("Remove “"+p.title+"” from this workspace? The project stays in Studio. Separate invitations and review links stay active."))return;
      await call("team_detach",{workspace,project:p.id});
      await teamView(workspace)
    }));
    main.append(row)
  }
  body.append(main);
  if (mine) {
    const side=el("aside",null,"side team-access");
    const members=el("div",null,"team-list");
    members.append(teamMembers(workspace,team.members));
    const invite=teamInvite(workspace,async()=>{
      const updated=await call("team_open",{workspace});
      if(members.isConnected)members.replaceChildren(teamMembers(workspace,updated.members))
    });
    side.append(invite,members,
      details("Workspace settings",el("p","Removing a workspace ends team access. Your projects, feedback and separate links stay in Studio."),btn("Remove workspace",async()=>{
        if(!confirm("Remove “"+team.name+"” and all team invitations?"))return;
        await call("team_remove",{workspace});
        await teamDirectory()
      })));
    body.append(side)
  } else nav.append(btn("Leave workspace",async()=>{
    if(!confirm("Leave “"+team.name+"”? You’ll need a new invitation to join again."))return;
    await call("team_leave",{workspace});
    await teamDirectory()
  }));
  renderTeam(nav,intro,body)
}
async function joinWorkspace(token) {
  const request = ++epoch;
  let team;
  try { team = await call("team_preview",{ticket:token}) }
  catch (e) {
    if (request!==epoch) return;
    if (e.status!==403) throw e;
    renderTeam(teamIntro("Check your invitation","This link may have expired, been used or belong to a different account. Check the account you signed in with or ask the owner for a new invitation.","Team workspace"),
      box(btn("Your workspaces",()=>teamDirectory()),link("Account","/account")));
    return
  }
  if (request !== epoch) return;
  renderTeam(teamIntro(team.name,roleHelp[team.role],"Team invitation · "+roleNames[team.role]),
    el("p","Until "+teamDate(team.expiry)+", you’ll have access to all projects in this workspace, including projects added later."),
    box(btn("Accept invitation",async()=>{
      const result=await call("accept",{ticket:token});
      ticket="";
      await teamView(result.workspace)
    },"primary"),link("Back to Studio","/studio")))
}
function readOnlySystem() {
  const entries=[];
  function collect(t,prefix="") {
    for (const [name,v] of Object.entries(t)) {
      if(!v.$type){collect(v,prefix+name+".");continue}
      const value=v.$type==="color"?"#"+v.$value.components.map(c=>Math.round(c*255).toString(16).padStart(2,"0")).join(""):v.$type==="dimension"?v.$value.value+" px":v.$value;
      entries.push(el("p",prefix+name+" · "+value))
    }
  }
  collect(data.system.tokens);
  return details("Design system",el("p","Read only · "+data.changes.length+" differences"),...entries,
    btn("Export system",()=>download(data.system,"idemind.json")))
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
 panel.append(btn("Create review link",()=>issue("review")),el("p","A separate project invitation gives the first signed-in recipient 30 days of editor access, including future versions. Removing workspace access will not revoke this link."),btn("Invite teammate",()=>issue("member")),out);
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
 let value;
 try { value=await call("open",{offset:start}) }
 catch(e){
   if(version!==epoch)return;
   if(e.status!==403||!target.grant?.startsWith("w_"))throw e;
   scope={};data=null;pages=[];image=null;
   renderTeam(teamIntro("Project unavailable","The project may have moved or your access may have ended. Check your workspaces for the current list.","Team workspace"),
     btn("Your workspaces",()=>teamDirectory()));
   return
 }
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
   const canEdit=["owner","member","editor"].includes(data.role);
   tools.append(coverage,canEdit?systemPanel():readOnlySystem());
   const team = data.workspace;
   if(team){
      top.append(btn("← "+team.name,()=>teamView(team.id)),el("small",roleNames[data.role],"team-role"));
   }else if(data.role==="owner"){
      const selectedProject={id:target.project,title:data.title};
      top.append(btn("Add to workspace",()=>teamDirectory(selectedProject)))
   }else if(data.role==="member")top.append(el("small","Project editor","team-role"));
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
     if(data.role==="viewer")frame.classList.add("read-preview");
     else p.img.onclick=e=>{const rect=p.img.getBoundingClientRect();place((e.clientX-rect.left)/rect.width,(e.clientY-rect.top)/rect.height)};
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
     if(data.role==="viewer")comments.append(el("h3","Feedback"),el("p","You have read-only access."));
     else comments.append(el("h3","Feedback"),el("p","Select a point on the design, then add a comment."),note,box(btn("Center pin",()=>place(.5,.5)),btn("Post comment",()=>respond("comment"),"primary")));
     if(guest)comments.append(btn("Approve this option",()=>respond("approval")));
     else for(const [i,r] of data.notes.filter(r=>r.item.id===ref.id&&r.item.page===ref.page&&r.item.sha===p.sha).entries()){
       let row=el("div",null,"row");
       if(r.kind==="approval")row.append(el("p",r.closed?"Earlier choice":"Chosen via review link"));
       else {
         if(!r.closed)pin(r.x,r.y,i+1);
         row.append(el("p",(i+1)+" · "+r.note+(r.closed?" · Resolved":"")));
         if(["editor","member","owner"].includes(data.role))row.append(btn(r.closed?"Reopen":"Resolve",async()=>{await call("resolve",{id:r.id,closed:!r.closed});r.closed=!r.closed;await draw()}))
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
 nav.append(link("Studio","/studio"),btn("Teams",()=>teamDirectory(),"team-link"),link("Account","/account"));
 if(ticket==="teams")return teamDirectory();
 if(ticket.startsWith("w."))return joinWorkspace(ticket);
 if(ticket){say();root.append(el("h1","Join a project"),btn("Accept invitation",async()=>openProject(await call("accept",{ticket})),"primary"));return}
 await catalog()
}
start().catch(showError)
