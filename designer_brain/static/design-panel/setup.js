/* SPDX-License-Identifier: MPL-2.0
 * This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */
/* Capabilities are evidence states, never automatic connection or installation. */
(function(root) {
  'use strict';
  const registry = [
    ['photoshop','Photoshop'],['illustrator','Illustrator'],['indesign','InDesign'],
    ['figma','Figma'],['canva','Canva'],['cli','Command-line workflow'],
    ['desktop_outlook','Desktop Outlook'],['drive','Google Drive'],['other','Other application or workflow']
  ].map(([id,name])=>({id,name,route:'Verify the user-selected route in this host',
    available:'Unknown until actual operations are checked',requires:'Applicable user choice, task fit and current authorization; selection does not connect a tool'}));
  function otherApp(value) {
    return typeof value==='string'&&value.trim().length<=80&&!/[\x00-\x1f\x7f]|:\/\//.test(value)?value.trim():'';
  }
  function capability(id,facts={}) {
    const record=registry.find(r=>r.id===id);
    if(!record)throw new Error('Unknown application');
    const status={};
    for(const field of ['detected','authorized','connected','tested','stale'])status[field]=typeof facts[field]==='boolean'?facts[field]:null;
    return {...record,...status,checked_at:typeof facts.checked_at==='string'&&facts.checked_at.length<=200&&!/[\x00-\x1f\x7f]/.test(facts.checked_at)?facts.checked_at:null};
  }
  function choices(input={}) {
    return {apps:Array.from(new Set((Array.isArray(input.apps)?input.apps:[]).filter(id=>registry.some(r=>r.id===id)))),
      other_app:Array.isArray(input.apps)&&input.apps.includes('other')?otherApp(input.other_app):'',
      source:['local_file','drive_file','mail','other','none'].includes(input.source)?input.source:'none',
      workflow:['on_demand','review_selected_changes'].includes(input.workflow)?input.workflow:'on_demand',
      connections_activated:false,persistent_watcher_active:false};
  }
  function safeUrl(value) {
    if(typeof value!=='string'||value.length>2000||/[\x00-\x20\x7f]/.test(value))return null;
    try {const u=new URL(value);return u.protocol==='https:'&&!u.username&&!u.password&&!u.search&&!u.hash?u.href:null;}catch(_){return null;}
  }
  const api={registry,capability,choices,safeUrl};
  if(typeof module!=='undefined'&&module.exports)module.exports=api;else root.IdemindSetup=api;
})(globalThis);
