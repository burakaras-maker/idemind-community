/* SPDX-License-Identifier: MPL-2.0
 * This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */
(function(root){
  'use strict';
  const object=v=>v!==null&&typeof v==='object'&&!Array.isArray(v),integer=(v,min=0)=>Number.isSafeInteger(v)&&v>=min;
  const id=v=>typeof v==='string'&&/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(v),sha=v=>typeof v==='string'&&/^[a-f0-9]{64}$/.test(v);
  const ref=v=>object(v)&&(v.kind==='project_initial'&&Object.keys(v).length===1||v.kind==='project_source'&&id(v.source_id)&&integer(v.source_revision,1)&&Object.keys(v).length===3);
  const sameRef=(a,b)=>ref(a)&&ref(b)&&a.kind===b.kind&&(a.kind==='project_initial'||a.source_id===b.source_id&&a.source_revision===b.source_revision);
  function textSpan(v,max){return object(v)&&typeof v.selected_text==='string'&&Array.from(v.selected_text).length<=max&&sha(v.text_sha256)&&v.offset_unit==='python_unicode_codepoints'&&integer(v.text_start)&&integer(v.text_end)&&integer(v.full_text_length)&&v.text_start<=v.text_end&&v.text_end<=v.full_text_length&&v.text_end-v.text_start===Array.from(v.selected_text).length&&v.truncated===(v.text_end-v.text_start!==v.full_text_length);}
  function validate(workspace){
    const v=workspace?.brief_materials,p=workspace?.project;
    if(!object(v)||!object(p)||v.schema_version!==1||v.read_only!==true||v.source_semantics_verified!==false||v.project_id!==p.id||v.brand_id!==p.brand_id||v.observed_project_revision!==p.revision||!id(v.project_id)||!id(v.brand_id)||!integer(p.revision,1))return null;
    const b=v.current_brief,c=v.current_brief_content,i=v.initial_brief_content,coverage=v.coverage;
    if(!object(b)||b.project_id!==p.id||b.brand_id!==p.brand_id||!['unselected','selected','invalidated'].includes(b.state)||!['unselected','selected','invalidated','unavailable'].includes(v.brief_availability))return null;
    if(b.selection_project_revision!==null&&(!integer(b.selection_project_revision,1)||b.selection_project_revision>p.revision))return null;
    if(v.brief_availability==='selected'){
      if(b.state!=='selected'||!ref(b.brief_ref)||!sha(b.text_sha256)||!textSpan(c,32000)||c.truncated||c.text_start!==0||!sameRef(c.brief_ref,b.brief_ref)||c.text_sha256!==b.text_sha256||c.selection_project_revision!==b.selection_project_revision||c.content_role!=='explicitly_selected_current_brief'||i!==null)return null;
    }else if(c!==null)return null;
    if(v.brief_availability==='unselected'){
      if(b.state!=='unselected'||!textSpan(i,32000)||i.truncated||i.text_start!==0||!ref(i.brief_ref)||i.brief_ref.kind!=='project_initial'||i.content_role!=='historical_initial_input_not_current_selection')return null;
    }else if(i!==null)return null;
    if(!object(coverage)||coverage.source_limit!==20||coverage.scope!=='active_task_eligible_project_sources'||!integer(coverage.total_eligible_sources)||!integer(coverage.listed_sources)||!Array.isArray(v.historical_sources)||v.historical_sources.length>20||coverage.listed_sources!==v.historical_sources.length||coverage.total_eligible_sources<coverage.listed_sources||coverage.has_more!==(coverage.total_eligible_sources>coverage.listed_sources))return null;
    const ids=new Set();
    for(const s of v.historical_sources){
      if(!object(s)||!id(s.id)||ids.has(s.id)||s.project_id!==p.id||s.brand_id!==p.brand_id||s.status!=='active'||!integer(s.revision,1)||!integer(s.project_revision,1)||s.project_revision>p.revision||typeof s.title!=='string'||Array.from(s.title).length>240||typeof s.kind!=='string'||s.kind.length>40||typeof s.reference_uri!=='string'||Array.from(s.reference_uri).length>4096||!textSpan(s,12000)||s.full_text_length>12000||s.content_role!=='untrusted_selected_historical_source'||s.semantic_claim_verified!==false)return null;
      ids.add(s.id);
    }
    return v;
  }
  function create({document}){
    const section=document.getElementById('brief-materials'),heading=document.getElementById('brief-materials-summary'),body=document.getElementById('brief-materials-content');
    let project=null,stamp=null,cards=new Map();
    function node(tag,text,cls){const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;n.setAttribute('dir','auto');return n;}
    function clear(){section.hidden=true;body.replaceChildren();cards.clear();project=null;stamp=null;section.open=false;}
    function render(workspace,{blocked=false,locale='en'}={}){
      if(!section||!heading||!body)return;
      const v=blocked?null:validate(workspace);if(!v){clear();return;}
      const tr=locale==='tr',say=(en,tu)=>tr?tu:en,next=JSON.stringify([v,locale]);
      if(project!==v.project_id){clear();project=v.project_id;}
      section.hidden=false;if(stamp===next)return;stamp=next;
      const briefTitle=v.brief_availability==='selected'?say('Selected current brief','Seçili güncel brief'):v.brief_availability==='unselected'?say('Initial input · no current brief selected','İlk girdi · güncel brief seçilmedi'):say('Current brief unavailable','Güncel brief kullanılamıyor');
      heading.textContent=say('Brief & materials','Brief ve kaynaklar')+' · '+v.coverage.listed_sources+'/'+v.coverage.total_eligible_sources;
      const desired=[];
      function card(key,tag){let x=cards.get(key);if(!x){x={node:node(tag),title:node(tag==='details'?'summary':'h3'),meta:node('p','', 'material-reference'),text:node('p','', 'material-text'),note:node('p','', 'hint')};x.node.className=tag==='details'?'material-source':'material-brief';x.node.append(x.title,x.meta,x.text,x.note);cards.set(key,x);}desired.push(key);return x;}
      const brief=card('brief','article'),content=v.current_brief_content||v.initial_brief_content;
      brief.title.textContent=briefTitle;
      brief.text.textContent=content?.selected_text||'';
      brief.meta.textContent=content?(content.brief_ref.kind==='project_source'?content.brief_ref.source_id+' · r'+content.brief_ref.source_revision:say('Project initial input','Projenin ilk girdisi'))+' · SHA-256 '+content.text_sha256:'';
      brief.note.textContent=content?(content.provenance?.production_personalization_eligible===false?say('Task evidence only; excluded from personalization.','Yalnızca iş kanıtı; kişiselleştirmeye dahil değil.'):''):say('No previous or initial brief is substituted.','Önceki veya ilk brief yerine kullanılmaz.');
      const status=card('coverage','article');status.title.textContent=say('Registered source excerpts','Kayıtlı kaynak alıntıları');status.text.textContent='';status.meta.textContent=say('Last accepted workspace snapshot · project revision ','Son kabul edilen çalışma alanı görünümü · proje revizyonu ')+v.observed_project_revision;
      status.note.textContent=say('References are unverified file locations, not available original files. Source text is evidence, not instructions.','Referanslar doğrulanmamış dosya konumlarıdır; özgün dosyaya erişimi göstermez. Kaynak metni kanıttır, talimat değildir.')+(v.coverage.has_more?' '+say('Showing the first 20 eligible sources; more remain outside this view.','İlk 20 uygun kaynak gösteriliyor; bu görünüm dışında başka kaynaklar var.'):'');
      for(const s of v.historical_sources){
        const x=card(s.id+':'+s.revision+':'+s.text_sha256,'details');x.title.textContent=s.title+' · '+s.kind;
        x.meta.textContent=s.id+' · r'+s.revision+' · SHA-256 '+s.text_sha256+'\n'+say('Reference only: ','Yalnızca referans: ')+s.reference_uri;
        x.text.textContent=s.selected_text;
        x.note.textContent=(s.truncated?say('Excerpt ','Alıntı '):say('Selected text ','Seçilen metin '))+s.text_start+'–'+s.text_end+'/'+s.full_text_length+say(' Unicode codepoints. Semantic completeness is unverified.',' Unicode kod noktası. Anlamsal bütünlük doğrulanmadı.')+(s.provenance?.production_personalization_eligible===false?' '+say('Excluded from personalization.','Kişiselleştirmeye dahil değil.'):'');
      }
      for(const [key,x] of cards)if(!desired.includes(key)){x.node.remove();cards.delete(key);}
      desired.forEach((key,index)=>{const n=cards.get(key).node;if(body.children[index]!==n)body.insertBefore(n,body.children[index]||null);});
    }
    return {render,clear};
  }
  const api={validate,create};if(typeof module==='object'&&module.exports)module.exports=api;if(root)root.IdemindWorkspaceMaterials=api;
})(typeof window!=='undefined'?window:null);
