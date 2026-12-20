/* SPDX-License-Identifier: MPL-2.0
 * This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */
/* Source-backed graph projection. Coordinates are presentation, never learned neurons. */
(function(root) {
  'use strict';
  class ContextError extends Error { constructor(code,message) { super(message); this.code=code; } }
  const types = ['brand','project','workflow','memory','artifact','feedback','source','trace'];
  const labels = {brand:'Marka',project:'Proje',workflow:'İş akışı',memory:'Kural',artifact:'Sürüm',feedback:'Geri bildirim',source:'Kaynak',trace:'Karar izi'};
  function artifactVersionLabel(record,sequence=record?.artifact_sequence,locale='tr') {
    const d=record?.design_version,object=x=>x!==null&&typeof x==='object'&&!Array.isArray(x);
    const exact=(x,keys)=>object(x)&&Object.keys(x).sort().join('|')===keys.slice().sort().join('|');
    const positive=x=>Number.isSafeInteger(x)&&x>0;
    const base=d?.base,validBase=base===null||exact(base,['artifact_id','sha256'])&&typeof base.artifact_id==='string'&&base.artifact_id.length>0&&Array.from(base.artifact_id).length<=200&&base.artifact_id.trim()===base.artifact_id&&!/[\u0000-\u001f\u007f-\u009f]/.test(base.artifact_id)&&typeof base.sha256==='string'&&/^[a-f0-9]{64}$/.test(base.sha256);
    const valid=exact(d,['schema_version','policy_version','milestone','decision','basis','assessment','reason','base','semantic_verified','authorizes_execution'])&&d.schema_version===1&&d.policy_version==='meaningful-design-v1'
      &&['initial','new_milestone','retain_milestone','unclassified'].includes(d.decision)&&['current_user_instruction','reported_assessment','unassessed'].includes(d.basis)&&['significant','minor','uncertain'].includes(d.assessment)
      &&typeof d.reason==='string'&&d.reason.trim().length>0&&Array.from(d.reason).length<=500&&!/[\u0000-\u001f\u007f-\u009f]/.test(d.reason)&&validBase&&d.semantic_verified===false&&d.authorizes_execution===false
      &&(d.decision==='unclassified'?d.milestone===null:positive(d.milestone))&&(d.decision!=='initial'||d.milestone===1&&base===null)&&(!['new_milestone','retain_milestone'].includes(d.decision)||base!==null);
    const ordinal=positive(record?.artifact_sequence)?record.artifact_sequence:sequence;
    const saved=(locale==='tr'?'Kayıt':'Record')+(positive(ordinal)?' '+String(ordinal).padStart(2,'0'):'');
    const qualifier=valid&&d.decision==='retain_milestone'&&(d.assessment==='uncertain'||d.basis==='unassessed')?(locale==='tr'?' · Değişiklik değerlendirilmedi':' · Change not assessed'):'';
    return valid&&positive(d.milestone)?'V'+d.milestone+' · '+saved+qualifier:saved;
  }
  function workflowForInspection(row) {
    // Legacy inventory is not host/phase-filtered context. Keep its scope claims
    // visible without importing customer evidence or declaring applicability.
    const scope=row.preference_scope && typeof row.preference_scope==='object' && !Array.isArray(row.preference_scope)
      ? {version:row.preference_scope.version,host:row.preference_scope.host,kind:row.preference_scope.kind,phase:row.preference_scope.phase} : null;
    return {id:row.id,revision:row.revision,category:row.category,statement:row.statement,applies_when:row.applies_when,
      preference_scope:scope,scope_assurance:scope?(row.scope_assurance==='typed_caller_reported'?'typed_caller_reported':'unverified'):'legacy_unscoped',
      scope_human_intent_verified:false,workflow_scope_review_required:!scope||row.workflow_scope_review_required!==false,
      inspection_only:true};
  }
  function buildGraph(context, brands=[], projects=[]) {
    const nodes=new Map(), edges=[];
    const add=(type,record,label,referenceOnly=false)=>{
      if (!record || typeof record.id!=='string' || !record.id || record.id.length>200) return null;
      const key=type+':'+record.id;
      const rawLabel=label||(type==='artifact'&&!referenceOnly?artifactVersionLabel(record)+' · '+(record.name||labels[type]):record.title||record.name||record.statement||labels[type]);
      const safeLabel=typeof rawLabel==='string'?rawLabel.slice(0,500):labels[type];
      if (!nodes.has(key) || !referenceOnly) nodes.set(key,{key,id:record.id,type,label:safeLabel,record,referenceOnly});
      return key;
    };
    const edge=(from,to,relation,basis)=>{if(from&&to) edges.push({from,to,relation,basis});};
    for(const b of brands) add('brand',b);
    for(const p of projects) {if(context.brand && p.brand_id!==context.brand.id) throw new ContextError('scope_mismatch','Proje marka kapsamı uyuşmuyor.');edge(add('brand',context.brand),add('project',p),'belongs_to',p.id);}
    const brand=add('brand',context.brand), project=add('project',context.project);
    if(context.project && context.project.brand_id!==context.brand?.id) throw new ContextError('scope_mismatch','Proje kapsamı uyuşmuyor.');
    edge(brand,project,'belongs_to',context.project?.id);
    const scoped=(r)=>{
      if(r.brand_id!==context.brand?.id || (r.project_id && r.project_id!==context.project?.id)) throw new ContextError('scope_mismatch','Kayıt proje kapsamı uyuşmuyor.');
      return r;
    };
    const workflows=new Map((context.designer_memories||[]).filter(r=>r.category==='workflow').map(r=>[r.id,r]));
    for(const r of context.workflow_memories||[]) workflows.set(r.id,r);
    for(const r of workflows.values()) add('workflow',r,r.inspection_only?'İnceleme · '+(r.statement||labels.workflow):undefined);
    for(const r of context.designer_memories||[]) if(r.category!=='workflow') add('memory',r);
    for(const r of context.artifacts||[]) edge(project,add('artifact',scoped(r)),'registered_version',r.id);
    for(const r of context.feedback||[]) {
      edge(project,add('feedback',scoped(r),r.text||'Geri bildirim'),'feedback',r.id);
      edge('feedback:'+r.id,add('artifact',{id:r.artifact_id},'Sürüm referansı',true),'feedback_on',r.id);
    }
    for(const r of context.historical_sources||[]) edge(project,add('source',scoped(r)),'registered_source',r.id);
    for(const r of context.memories||[]) {
      const key=add('memory',scoped(r));edge(r.project_id?project:brand,key,'active_rule',r.id);
      const ref=r.source_ref, sourceId=ref?.source_id||ref?.feedback_id;
      if(sourceId) edge(key,add(ref.kind==='feedback'?'feedback':'source',{id:sourceId,project_id:ref.project_id},'Kanıt referansı',true),'derived_from',r.id);
    }
    const brief=context.current_brief;
    if(brief?.brief_ref?.source_id) edge(project,add('source',{id:brief.brief_ref.source_id,status:brief.state},'Seçili brief referansı',true),'brief_reference',context.project?.id);
    const decision=context.decision_context;
    if(decision?.latest_artifact) edge(project,add('artifact',scoped(decision.latest_artifact)),'latest_registered',decision.latest_artifact.id);
    const choice=decision?.selection;
    if(choice?.trace) {
      const key=add('trace',{...choice.trace,selection_state:choice.state},'Karar · '+choice.state);
      edge(project,key,'selection_event',choice.trace.id);
      if(choice.state==='selected' && choice.artifact) edge(key,add('artifact',scoped(choice.artifact)),'selected_artifact',choice.trace.id);
      if(choice.feedback_id) edge(key,add('feedback',{id:choice.feedback_id},'Karar kanıtı',true),'decision_evidence',choice.trace.id);
    }
    const unique=new Map(edges.map(e=>[[e.from,e.to,e.relation].join('|'),e]));
    return {nodes:Array.from(nodes.values()),edges:Array.from(unique.values()),coverage:context.coverage||{},labels,types};
  }
  class ContextController {
    constructor(call,onChange=()=>{}) {this.call=call;this.onChange=onChange;this.context=null;this.epoch=0;}
    async loadProject(projectId) {
      // Include identity lookup in the same supersession boundary as context.
      const epoch=++this.epoch;
      let project;
      try {project=await this.call('get_project',{project_id:projectId});}
      catch(error) {if(epoch!==this.epoch)throw new ContextError('superseded','Daha yeni bir proje açıldı.');throw error;}
      if(epoch!==this.epoch)throw new ContextError('superseded','Daha yeni bir proje açıldı.');
      if(project?.id!==projectId || !project.brand_id)throw new ContextError('scope_mismatch','Proje kimliği uyuşmuyor.');
      return this.load({brand_id:project.brand_id,project_id:project.id});
    }
    async load(scope={}) {
      const epoch=++this.epoch;
      const read=async (name,args)=>{
        let result;
        try{result=await this.call(name,args);}
        catch(error){if(epoch!==this.epoch)throw new ContextError('superseded','Daha yeni bir proje açıldı.');throw error;}
        if(epoch!==this.epoch)throw new ContextError('superseded','Daha yeni bir proje açıldı.');
        return result;
      };
      let context=await read('get_design_context',scope);
      if((scope.brand_id && context.brand?.id!==scope.brand_id)||(scope.project_id && context.project?.id!==scope.project_id)) throw new ContextError('scope_mismatch','Bağlam farklı kapsama ait.');
      // Context inventories have independent cursors and share a bounded read budget.
      const workflows=new Map((context.workflow_memories||[]).map(r=>[r.id,r]));
      const fallback=!Array.isArray(context.workflow_memories);
      const designers=new Map((context.designer_memories||[]).map(r=>[r.id,fallback&&r.category==='workflow'?workflowForInspection(r):r]));
      let fallbackMore=false;
      // Backward compatibility uses the existing paginated personal inventory.
      // Strip source_ref/quotes immediately so customer evidence never enters the graph.
      if(fallback) {
        for(let offset=0;offset<1000;offset+=100) {
          const page=await read('list_designer_memories',{status:'active',limit:100,offset});
          if(!Array.isArray(page))throw new ContextError('invalid_context','Invalid personal inventory');
          for(const row of page)if(row.category==='workflow'&&row.status==='active')workflows.set(row.id,workflowForInspection(row));
          fallbackMore=page.length===100;if(!fallbackMore)break;
        }
      }
      const memories=new Map((context.memories||[]).map(r=>[r.id,r]));
      let coverage={...context.coverage};
      const cursors=new Set();
      for(let page=0;page<9 && (coverage.next_workflow_offset!=null || coverage.next_memory_offset!=null || coverage.next_designer_offset!=null);page++) {
        const cursor=[coverage.next_workflow_offset,coverage.next_memory_offset,coverage.next_designer_offset].join(':');
        if(cursors.has(cursor))throw new ContextError('stale_cursor','Context pagination did not advance');
        cursors.add(cursor);
        const args={...scope,workflow_offset:coverage.next_workflow_offset??coverage.workflow_offset??0,memory_offset:coverage.next_memory_offset??coverage.memory_offset??0};
        // Do not send a new argument to legacy servers that do not expose it.
        if(coverage.designer_offset!=null || coverage.next_designer_offset!=null)args.designer_offset=coverage.next_designer_offset??coverage.designer_offset;
        const next=await read('get_design_context',args);
        if(next.brand?.id!==context.brand?.id || next.project?.id!==context.project?.id) throw new ContextError('scope_mismatch','Sayfalama kapsamı değişti.');
        for(const r of next.workflow_memories||[]) workflows.set(r.id,fallback?workflowForInspection(r):r);
        for(const r of next.memories||[]) memories.set(r.id,r);
        for(const r of next.designer_memories||[]) designers.set(r.id,fallback&&r.category==='workflow'?workflowForInspection(r):r);
        coverage={...next.coverage};
      }
      if(epoch!==this.epoch) throw new ContextError('superseded','Daha yeni bir proje açıldı.');
      if(fallback)coverage={...coverage,workflow_inventory_inspection_only:true,more_workflow_memories:!!coverage.more_workflow_memories||fallbackMore};
      context={...context,workflow_memories:Array.from(workflows.values()),designer_memories:Array.from(designers.values()),memories:Array.from(memories.values()),coverage};
      buildGraph(context); // Scope validation precedes display.
      this.context=context;this.onChange(context);return context;
    }
  }
  const api={buildGraph,ContextController,ContextError,labels,types,artifactVersionLabel};
  if(typeof module!=='undefined'&&module.exports) module.exports=api;else root.IdemindBrain=api;
})(globalThis);
