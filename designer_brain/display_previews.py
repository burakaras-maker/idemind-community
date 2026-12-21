# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Permanent, page-bound display pixels. Never an original or editable source."""
from __future__ import annotations
import base64
import hashlib
import io
import json
import math
from pathlib import Path
import re
import shutil
import time

BLOB_OPERATION = 'permanent_display_preview_v1'
INGEST_OPERATION = 'ingest_artifact_display_preview_v1'
EVENT = 'artifact_display_preview_archived'
FORMAT = 'idemind.display-preview.v1'
CONTENT_FORMAT = 'idemind.display-preview-content.v1'
MAX_PREVIEW_BYTES = 1_000_000
MAX_RECORD_BYTES = 4 * ((MAX_PREVIEW_BYTES + 2) // 3) + 4096
MAX_MANIFEST_BYTES = 8192
MAX_JSON_EXPORT_BYTES = 32 * 1024 * 1024
MAX_PAGES = 100


def error(code, message):
    from .store import BrainStoreError
    return BrainStoreError(code, message)


def permanent_media_usage(store):
    """Both codecs share one atomic admission budget; neither codec is rewritten."""
    from .media_quota import usage
    totals, accounts = usage(store._db, (store._tenant_id,))
    return accounts[store._tenant_id][1], totals[1]


def media_capacity(store, size=0):
    """Read account headroom without exposing other accounts or host disk sizes.

    This is an observation, not a reservation. The write transaction must check
    the same limits again immediately before storing any page or original.
    """
    from .media_policy import media_limits
    limits=media_limits()
    account_limit,service_limit=limits['account_bytes'],limits['service_bytes']
    account,total=permanent_media_usage(store)
    reasons=[]
    if account+size>account_limit:reasons.append('account_capacity')
    if total+size>service_limit:reasons.append('service_capacity')
    database=store._db.execute('PRAGMA database_list').fetchone()[2]
    if database:
        try:
            if shutil.disk_usage(Path(database).parent).free < size*2+64*1024*1024:
                reasons.append('disk_headroom')
        except OSError:
            # Reading saved pages must still work if an optional capacity probe
            # is unavailable. A write cannot treat unknown headroom as free space.
            reasons.append('disk_headroom_unknown')
    return {'account_used_bytes':account,'account_limit_bytes':account_limit,
            'account_remaining_bytes':max(0,account_limit-account),'limit_source':limits['source'],
            'required_bytes':size,'fits_now':not reasons,'reasons':reasons,
            'reservation_created':False,'existing_media_preserved':True}


def check_media_capacity(store, size):
    capacity=media_capacity(store,size)
    if not capacity['fits_now']:
        from .store import BrainStoreError
        raise BrainStoreError('archive_capacity',
            'This media capture does not fit the current storage budget. Existing files and previews remain preserved; do not repeat the unchanged upload.',
            media_capacity=capacity)


def display_capture_plan(store, manifests, planned_pages):
    """Bounded whole-batch estimate from caller-measured prepared page sizes."""
    if type(planned_pages) is not list or not 1<=len(planned_pages)<=MAX_PAGES:
        raise error('validation_error','A capture plan needs 1 to 100 measured display pages')
    pages={}
    for page in planned_pages:
        if (type(page) is not dict or set(page)!={'page_index','byte_size'}
                or type(page['page_index']) is not int or not 1<=page['page_index']<=MAX_PAGES
                or type(page['byte_size']) is not int or not 1<=page['byte_size']<=MAX_PREVIEW_BYTES
                or page['page_index'] in pages):
            raise error('validation_error','Capture pages need unique indices and bounded measured byte sizes')
        pages[page['page_index']]=page['byte_size']
    counts={value['declared_page_count'] for value in manifests.values() if value['declared_page_count'] is not None}
    if counts and max(pages)>next(iter(counts)):
        raise error('evidence_mismatch','Capture plan exceeds this artifact\'s declared page count')
    missing=sorted(set(pages)-set(manifests))
    # Base64 plus the existing bounded blob and manifest envelopes. This is an
    # upper estimate, not an exact incoming file measurement or storage grant.
    required = sum(4*((pages[index]+2)//3)+4096+MAX_MANIFEST_BYTES for index in missing)
    return {'state':'already_stored' if not missing else 'estimated',
            'measurement_basis':'caller_reported_prepared_display_bytes',
            'estimate_basis':'base64_size_plus_bounded_record_and_manifest_envelopes',
            'planned_pages':[{'page_index':index,'byte_size':pages[index]} for index in sorted(pages)],
            'planned_page_indices':sorted(pages),'new_page_indices':missing,
            'already_stored_page_indices':sorted(set(pages)&set(manifests)),
            'already_stored_action':'reuse_existing_receipt; incoming_pixels_not_compared',
            'capacity':media_capacity(store,required),'whole_document_coverage_verified':False}


def validate_preview(preview, maximum=MAX_PREVIEW_BYTES):
    from .artwork import preview_dimensions
    try:
        if type(preview) is not dict or set(preview)!={'sha256','data_url','derived'} or preview['derived'] is not True:
            raise ValueError
        if type(preview['sha256']) is not str or re.fullmatch(r'[a-f0-9]{64}',preview['sha256']) is None:
            raise ValueError
        if type(preview['data_url']) is not str or len(preview['data_url'])>4*((maximum+2)//3)+32:
            raise ValueError
        match=re.fullmatch(r'data:image/(png|jpeg);base64,([A-Za-z0-9+/]+={0,2})',preview['data_url'])
        if not match:raise ValueError
        raw=base64.b64decode(match[2],validate=True)
        if not 0<len(raw)<=maximum or base64.b64encode(raw).decode('ascii')!=match[2] or hashlib.sha256(raw).hexdigest()!=preview['sha256']:
            raise ValueError
        width,height=preview_dimensions(raw,'image/'+match[1])
        if width>1600 or height>1600:raise ValueError
        return raw,'image/'+match[1],width,height
    except (ValueError,TypeError,KeyError):
        raise error('display_preview_invalid','Display preview failed its bounded pixel identity check') from None


def measure_admitted_display_image(source):
    """Measure one admitted image buffer; return only digest, geometry and display pixels."""
    from .host_files import _worker_input,_run_worker,WRITE_INGEST_HOST_FILES,_WORKER_ERRORS,HostFileError,MAX_HOST_PREVIEW_BYTES
    from .raster_evidence import validate_measurement
    try:
        request=_worker_input(source,None,operation=WRITE_INGEST_HOST_FILES,measure=True)
        result=json.loads(_run_worker(request,operation=WRITE_INGEST_HOST_FILES))
        if type(result) is not dict:raise ValueError
        if 'error' in result:
            failure=result['error']
            if set(result)!={'error'} or type(failure) is not dict or set(failure)!={'code','message'} or failure.get('code') not in _WORKER_ERRORS:
                raise ValueError
            raise HostFileError(failure['code'],_WORKER_ERRORS[failure['code']])
        if set(result)!={'original_sha256','preview','raster_dimensions'}:raise ValueError
        if type(result['original_sha256']) is not str or re.fullmatch(r'[a-f0-9]{64}',result['original_sha256']) is None:raise ValueError
        validate_measurement(result['raster_dimensions'],result['original_sha256'])
        return bounded_display_image(result,MAX_HOST_PREVIEW_BYTES)
    except HostFileError:raise
    except Exception:
        raise HostFileError('host_file_unavailable','Display preview could not be prepared safely') from None


def bounded_display_image(result, maximum):
    """Scale an already validated raster to the permanent display allowance."""
    from .host_files import HostFileError
    raw,_,_,_=validate_preview(result['preview'],maximum)
    from PIL import Image
    with Image.open(io.BytesIO(raw),formats=['PNG','JPEG']) as image:
        image.load();alpha='A' in image.getbands() or 'transparency' in image.info
        image=image.convert('RGBA' if alpha else 'RGB');image.thumbnail((1600,1600),Image.Resampling.LANCZOS)
        clean=Image.new('RGBA' if alpha else 'RGB',image.size);clean.paste(image)
        for _ in range(8):
            out=io.BytesIO();clean.save(out,format='PNG' if alpha else 'JPEG',**({'optimize':True} if alpha else {'quality':82,'optimize':True}))
            pixels=out.getvalue()
            if len(pixels)<=MAX_PREVIEW_BYTES:
                preview={'sha256':hashlib.sha256(pixels).hexdigest(),'derived':True,
                    'data_url':'data:'+('image/png' if alpha else 'image/jpeg')+';base64,'+base64.b64encode(pixels).decode('ascii')}
                validate_preview(preview);return {'original_sha256':result['original_sha256'],'preview':preview,'raster_dimensions':result['raster_dimensions']}
            clean.thumbnail((max(1,int(clean.width*.75)),max(1,int(clean.height*.75))),Image.Resampling.LANCZOS)
    raise HostFileError('host_file_too_large','A bounded display preview could not be prepared')


def prepare_display_preview(source):
    """Prepare display pixels without retaining the received original body."""
    return measure_admitted_display_image(source)["preview"]


class DisplayPreviewMixin:
    def _display_identity(self, artifact, page_index):
        return {'tenant_id':self._tenant_id,'project_id':artifact['project_id'],'artifact_id':artifact['id'],
                'artifact_sha256':artifact['sha256'],'role':'display_preview','page_index':page_index}

    @staticmethod
    def _display_key(identity):
        from .store import _json
        return 'display-preview:'+hashlib.sha256(_json(identity).encode()).hexdigest()

    def _display_preview_payload(self,project_id,artifact_id,artifact_sha256,expected_revision,request_key,
                                 source_label,mime_type=None,page_index=1,declared_page_count=None):
        from .store import _identifier,_revision,_sha256
        from .artwork_source import require_artwork_source
        project_id=_identifier(project_id,'project_id');artifact_id=_identifier(artifact_id,'artifact_id')
        artifact_sha256=_sha256(artifact_sha256,'artifact_sha256');expected_revision=_revision(expected_revision)
        _identifier(request_key,'request_key')
        if len(request_key)>128 or type(source_label) is not str or not 0<len(source_label)<=8192 or mime_type not in (None,'image/png','image/jpeg'):
            raise error('validation_error','Display capture needs a bounded image source and stable key')
        if type(page_index) is not int or not 1<=page_index<=MAX_PAGES or declared_page_count is not None and (type(declared_page_count) is not int or not page_index<=declared_page_count<=MAX_PAGES):
            raise error('validation_error','Display page index/count is outside the bounded range')
        _,artifact=self._workspace_artifact(project_id,artifact_id,artifact_sha256)
        require_artwork_source(self,artifact)
        self._provenance_require('artifact',artifact_id,allow_qa=True,purpose='task')
        return {'identity':self._display_identity(artifact,page_index),'expected_revision':expected_revision,
            'source_label_sha256':hashlib.sha256(source_label.encode()).hexdigest(),'mime_type':mime_type,
            'declared_page_count':declared_page_count,'provenance_domain':self._provenance_domain()}

    def _display_manifests(self,artifact):
        """Bound all page metadata before decoding any private preview blob."""
        from .store import _json
        events=self._db.execute('SELECT CASE WHEN length(CAST(payload_json AS BLOB))<=? THEN payload_json END AS payload_json '
            'FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type=\'artifact\' AND entity_id=? AND event_type=? ORDER BY event_id LIMIT ?',
            (MAX_MANIFEST_BYTES,self._tenant_id,artifact['project_id'],artifact['id'],EVENT,MAX_PAGES+1)).fetchall()
        keys=[self._display_key(self._display_identity(artifact,index)) for index in range(1,MAX_PAGES+1)]
        from .storage import SIZE_SQL, manifest_size
        marks=self._db.execute('SELECT request_key,payload_hash,' + SIZE_SQL + 'FROM brain_idempotency '
            'WHERE tenant_id=? AND operation=? AND request_key IN ('+','.join('?' for _ in keys)+')',(self._tenant_id,BLOB_OPERATION,*keys)).fetchall()
        blobs={row['request_key']:row for row in marks};manifests={}
        try:
            if len(events)>MAX_PAGES:raise ValueError
            for event in events:
                value=json.loads(event['payload_json'])
                if type(value) is not dict or set(value)!={'format','identity','blob_key','payload_sha256','encoded_size','preview_sha256','byte_size','width','height','mime_type','created_at','declared_page_count'} or value['format']!=FORMAT:
                    raise ValueError
                identity=value['identity'];index=identity.get('page_index') if type(identity) is dict else None
                if type(index) is not int or not 1<=index<=MAX_PAGES or index in manifests or identity!=self._display_identity(artifact,index):raise ValueError
                if value['blob_key']!=self._display_key(identity):raise ValueError
                for field in ('payload_sha256','preview_sha256'):
                    if type(value[field]) is not str or re.fullmatch(r'[a-f0-9]{64}',value[field]) is None:raise ValueError
                if type(value['encoded_size']) is not int or not 0<value['encoded_size']<=MAX_RECORD_BYTES or type(value['byte_size']) is not int or not 0<value['byte_size']<=MAX_PREVIEW_BYTES:raise ValueError
                if any(type(value[field]) is not int or not 1<=value[field]<=1600 for field in ('width','height')):raise ValueError
                if value['mime_type'] not in ('image/png','image/jpeg') or type(value['created_at']) not in (int,float) or not math.isfinite(value['created_at']) or not 0<value['created_at']<1e12:raise ValueError
                count=value['declared_page_count']
                if count is not None and (type(count) is not int or not index<=count<=MAX_PAGES):raise ValueError
                mark=blobs.get(value['blob_key'])
                if mark is None or mark['payload_hash']!=value['payload_sha256'] or manifest_size(mark,self._tenant_id,BLOB_OPERATION,value['blob_key'])!=value['encoded_size']:raise ValueError
                manifests[index]=value
            if set(blobs)!={v['blob_key'] for v in manifests.values()}:raise ValueError
            counts={v['declared_page_count'] for v in manifests.values() if v['declared_page_count'] is not None}
            if len(counts)>1 or counts and max(manifests)>next(iter(counts)):raise ValueError
            return manifests
        except (ValueError,TypeError,KeyError):
            raise error('display_preview_corrupt','Saved display-page binding failed its identity check') from None

    @staticmethod
    def _display_coverage(manifests):
        indices=sorted(manifests);counts={v['declared_page_count'] for v in manifests.values() if v['declared_page_count'] is not None}
        count=next(iter(counts)) if counts else None
        return {'state':'full' if count is not None and indices==list(range(1,count+1)) else 'partial',
            'basis':'caller_declared_page_count','declared_page_count':count,'stored_page_indices':indices,
            'original_page_count_verified':False}

    @staticmethod
    def _display_receipt(manifest):
        identity=manifest['identity']
        return {'state':'stored','role':'display_preview','artifact_id':identity['artifact_id'],'artifact_sha256':identity['artifact_sha256'],
            'page_index':identity['page_index'],'declared_page_count':manifest['declared_page_count'],
            'preview_sha256':manifest['preview_sha256'],'byte_size':manifest['byte_size'],'mime_type':manifest['mime_type'],
            'width':manifest['width'],'height':manifest['height'],'retention':'until_account_deletion','expires_at':None,
            'source_binding':'caller_declared','original_bytes_verified':False,'original_stored':False,'editable_source':False}

    def _saved_display_preview(self,artifact,page_index=1):
        from .artwork_source import artwork_presentation_allowed
        from .store import _json
        if not artwork_presentation_allowed(self,artifact):return None
        manifest=self._display_manifests(artifact).get(page_index)
        if manifest is None:return None
        row=self._db.execute('SELECT CASE WHEN length(CAST(response_json AS BLOB))<=? THEN response_json END AS response_json '
            'FROM brain_idempotency WHERE tenant_id=? AND operation=? AND request_key=?',
            (MAX_RECORD_BYTES,self._tenant_id,BLOB_OPERATION,manifest['blob_key'])).fetchone()
        try:
            from .storage import decode_media
            encoded=decode_media(self._tenant_id,row['response_json'],manifest['payload_sha256'],
                                 BLOB_OPERATION,manifest['blob_key'],usage_db=self._studio_db)
            if type(encoded) is not str or len(encoded.encode())!=manifest['encoded_size'] or hashlib.sha256(encoded.encode()).hexdigest()!=manifest['payload_sha256']:raise ValueError
            payload=json.loads(encoded)
            if type(payload) is not dict or set(payload)!={'format','identity','created_at','preview'} or payload['format']!=CONTENT_FORMAT or payload['identity']!=manifest['identity'] or payload['created_at']!=manifest['created_at'] or _json(payload)!=encoded:raise ValueError
            raw,mime,width,height=validate_preview(payload['preview'])
            if (payload['preview']['sha256'],len(raw),mime,width,height)!=(manifest['preview_sha256'],manifest['byte_size'],manifest['mime_type'],manifest['width'],manifest['height']):raise ValueError
            return {'preview':payload['preview'],'receipt':self._display_receipt(manifest)}
        except (ValueError,TypeError,KeyError) as exc:
            if getattr(exc, "code", "") in ("media_unavailable", "media_configuration_invalid"):
                raise
            raise error('display_preview_corrupt','Saved display pixels failed their exact byte identity check') from None

    def _display_preview_owners(self,project_id,selected_artifact_id,limit):
        return self._db.execute('SELECT a.* FROM brain_artifacts a WHERE a.tenant_id=? AND a.project_id=? '
            'AND brain_provenance_task_eligible(\'artifact\',a.id) AND EXISTS(SELECT 1 FROM brain_events e '
            'WHERE e.tenant_id=a.tenant_id AND e.project_id=a.project_id AND e.entity_type=\'artifact\' AND e.entity_id=a.id '
            'AND e.event_type=? AND json_extract(e.payload_json,\'$.identity.artifact_sha256\')=a.sha256 '
            'AND json_extract(e.payload_json,\'$.identity.page_index\')=1) '
            'ORDER BY (a.id=?) DESC,a.project_revision DESC,a.id DESC LIMIT ?',
            (self._tenant_id,project_id,EVENT,selected_artifact_id,limit)).fetchall()

    def _received_display_binding(self,artifact,payload,request_key):
        """Internal already-admitted source fingerprint; never a fabricated handle."""
        from .store import _identifier,_sha256
        _identifier(request_key,"request_key")
        _,artifact=self._workspace_artifact(artifact["project_id"],artifact["id"],artifact["sha256"])
        source_hash=_sha256(payload["source_label_sha256"],"source_label_sha256")
        key="received-display:"+hashlib.sha256(request_key.encode("utf-8")).hexdigest()
        display={"identity":self._display_identity(artifact,1),"expected_revision":artifact["project_revision"],
            "source_label_sha256":source_hash,"mime_type":payload["mime_type"],"declared_page_count":1,
            "provenance_domain":self._provenance_domain()}
        return display,key

    def _display_preview_result(self,receipt,replay):
        identity={'artifact_id':receipt['artifact_id'],'artifact_sha256':receipt['artifact_sha256']}
        artifact=self._get('brain_artifacts','artifact',identity['artifact_id'])
        from .studio.library import enabled
        if enabled():
            try:
                verified=self._saved_display_preview(artifact,receipt['page_index'])
                status="verified" if verified and verified["receipt"]["preview_sha256"]==receipt["preview_sha256"] else "unverified"
            except Exception:
                status="unverified"
            identity['preview_sync']={"state":status,"page":receipt['page_index'],"retry":"get_artifact_preview_page"}
        return {**identity,'display_preview':receipt,'coverage':self._display_coverage(self._display_manifests(artifact)),
            'replay':replay,'original_bytes_verified':False,'original_stored':False,'rendered_verified':False,
            'delivery':self._artifact_delivery(artifact['project_id'],artifact['id'],artifact['sha256'])}

    def _display_preview_replay(self,payload,request_key):
        from .artwork_source import require_artwork_source
        identity=payload['identity'];_,artifact=self._workspace_artifact(identity['project_id'],identity['artifact_id'],identity['artifact_sha256'])
        require_artwork_source(self,artifact);self._provenance_require('artifact',artifact['id'],allow_qa=True,purpose='task')
        if identity!=self._display_identity(artifact,identity['page_index']) or payload['provenance_domain']!=self._provenance_domain():raise error('evidence_mismatch','Display capture scope changed')
        cached,_=self._cached(INGEST_OPERATION,request_key,payload)
        manifests=self._display_manifests(artifact)
        manifest=manifests.get(identity['page_index'])
        if cached is not None:
            if manifest is None or cached!=self._display_receipt(manifest):raise error('display_preview_corrupt','Display receipt differs from its immutable page')
            if self._saved_display_preview(artifact,identity['page_index']) is None:raise error('display_preview_corrupt','Display receipt has no pixels')
            return self._display_preview_result(cached,True)
        if manifest is not None:raise error('archive_conflict','This exact display page is already stored; reuse its receipt instead of replacing it')
        counts={v['declared_page_count'] for v in manifests.values() if v['declared_page_count'] is not None}
        count=payload['declared_page_count']
        if counts and count is not None and count not in counts or counts and identity['page_index']>next(iter(counts)) or count is not None and manifests and max(manifests)>count:
            raise error('evidence_mismatch','Display page count differs from the stored page set')
        return None

    def _commit_display_preview(self,payload,request_key,prepared):
        from .display_preview_policy import require_display_preview_write
        require_display_preview_write()
        from .store import _json
        raw,mime,width,height=validate_preview(prepared)
        with self._write():
            replay=self._display_preview_replay(payload,request_key)
            if replay is not None:return replay
            identity=payload['identity'];self._check_revision(self._project(identity['project_id']),payload['expected_revision'])
            created=time.time();blob={'format':CONTENT_FORMAT,'identity':identity,'created_at':created,'preview':prepared}
            encoded=_json(blob);size=len(encoded.encode());digest=hashlib.sha256(encoded.encode()).hexdigest();key=self._display_key(identity)
            manifest={'format':FORMAT,'identity':identity,'blob_key':key,'payload_sha256':digest,'encoded_size':size,
                'preview_sha256':prepared['sha256'],'byte_size':len(raw),'mime_type':mime,'width':width,'height':height,
                'created_at':created,'declared_page_count':payload['declared_page_count']}
            if size>MAX_RECORD_BYTES:raise error('display_preview_invalid','Display record exceeds its bounded budget')
            from .storage import save_media
            save_media(self,BLOB_OPERATION,key,digest,blob,manifest)
            self._event('artifact',identity['artifact_id'],1,EVENT,manifest,identity['project_id'])
            receipt=self._display_receipt(manifest);_,request_hash=self._cached(INGEST_OPERATION,request_key,payload)
            self._remember(INGEST_OPERATION,request_key,request_hash,receipt)
            return self._display_preview_result(receipt,False)

    def get_artifact_preview_manifest(self,artifact_id,offset=0,limit=20,planned_pages=None):
        from .lineage import _provenance__snapshot
        # Events, blob markers, quota and plan must share one read snapshot.
        # A concurrent page commit must not appear as a torn manifest.
        with _provenance__snapshot(self):
            return self._artifact_preview_manifest(artifact_id,offset,limit,planned_pages)

    def _artifact_preview_manifest(self,artifact_id,offset,limit,planned_pages):
        from .store import _page
        from .artwork_source import require_artwork_source
        limit,offset=_page(limit,offset)
        if limit>20 or offset>MAX_PAGES:raise error('validation_error','Use a bounded display-page metadata page')
        artifact=self._get('brain_artifacts','artifact',artifact_id);self._provenance_require('artifact',artifact_id,allow_qa=True,purpose='task');require_artwork_source(self,artifact)
        manifests=self._display_manifests(artifact);indices=sorted(manifests);chosen=indices[offset:offset+limit]
        display=self._document_page_display(artifact)
        plan=display_capture_plan(self,manifests,planned_pages) if planned_pages is not None else None
        return {'kind':'idemind.display-preview-manifest','project_id':artifact['project_id'],'artifact_id':artifact_id,
            'artifact_sha256':artifact['sha256'],'coverage':self._display_coverage(manifests),'pages':[{**self._display_receipt(manifests[index]),**({'display':display[index]} if index in display else {})} for index in chosen],
            'offset':offset,'next_offset':offset+limit if offset+limit<len(indices) else None,'original_bytes_verified':False,'editable_source':False,
            'media_capacity':plan['capacity'] if plan is not None else media_capacity(self),
            'capture_plan':plan}

    def get_artifact_preview_page(self,artifact_id,page_index=1):
        from .artwork_source import require_artwork_source
        if type(page_index) is not int or not 1<=page_index<=MAX_PAGES:raise error('validation_error','Invalid display page index')
        artifact=self._get('brain_artifacts','artifact',artifact_id);self._provenance_require('artifact',artifact_id,allow_qa=True,purpose='task');require_artwork_source(self,artifact)
        saved=self._saved_display_preview(artifact,page_index)
        if saved is None:raise error('display_preview_missing','This exact display page has not been stored')
        raw,mime,_,_=validate_preview(saved['preview']);suffix='.png' if mime=='image/png' else '.jpg'
        return {**saved['receipt'],'project_id':artifact['project_id'],'name':'preview-page-'+str(page_index).zfill(3)+suffix,
            'content_base64':base64.b64encode(raw).decode('ascii')}

    def get_artifact_preview_document(self,project_id,artifact_id,artifact_sha256):
        """Derive a transient viewing PDF from the complete stored display set."""
        from .artwork_source import require_artwork_source
        from .store import _sha256
        from .preview_documents import PreviewPage,PreviewDocumentError,MAX_TOTAL_BYTES,build_preview_pdf
        artifact_sha256=_sha256(artifact_sha256,'artifact_sha256')
        _,artifact=self._workspace_artifact(project_id,artifact_id,artifact_sha256)
        self._provenance_require('artifact',artifact_id,allow_qa=True,purpose='task');require_artwork_source(self,artifact)
        coverage=self._display_coverage(self._display_manifests(artifact))
        if coverage['state']!='full':raise error('display_preview_incomplete','All declared display pages are required for the viewing PDF')
        pages=[];total=0
        for index in coverage['stored_page_indices']:
            saved=self._saved_display_preview(artifact,index)
            if saved is None:raise error('display_preview_missing','A declared display page is missing')
            raw,mime,_,_=validate_preview(saved['preview']);total+=len(raw)
            if total>MAX_TOTAL_BYTES:raise error('input_budget_exceeded','The saved display pages exceed the viewing PDF budget')
            pages.append(PreviewPage(page_number=index,data=raw,mime_type=mime,sha256=saved['preview']['sha256']))
        try:
            pdf=build_preview_pdf(project_id=project_id,artifact_id=artifact_id,artifact_sha256=artifact_sha256,
                page_count=coverage['declared_page_count'],pages=pages)
        except PreviewDocumentError as exc:raise error(exc.code,str(exc)) from None
        return {'kind':'idemind.display-preview-document','project_id':project_id,'artifact_id':artifact_id,
            'artifact_sha256':artifact_sha256,'mime_type':'application/pdf','name':'viewing-copy.pdf',
            'content_sha256':pdf.sha256,'byte_size':pdf.byte_size,'page_count':pdf.page_count,'coverage':coverage,
            'view_copy':True,'original_bytes_verified':False,'original_file_access':False,'editable_source':False,
            'source_binding':'caller_declared_stored_pages','permanent_document_stored':False,
            'content_base64':base64.b64encode(pdf.data).decode('ascii')}
