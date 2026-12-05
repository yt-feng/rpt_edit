"""Preserve the original generation archive before reopening only unsatisfied requests."""
import hashlib, os, shutil
from pathlib import Path
from article_generation_progress import Progress, RECEIPT
from private_workflow_handoff import create_archive
from recover_report_articles import validate_source_evidence, PROVENANCE, read_json, digest, encoded
from progressive_wechat_delivery import load_plan, progressive_prefix
from contextlib import closing

PIN='b2dd149761cd4b74fb77f2af65a43524cab7e04b28fa1201f24b85075b3854cb'
def verify_copy(client,bucket,key,sha):
    h=hashlib.sha256()
    with closing(client.get_object(Bucket=bucket,Key=key)['Body']) as stream:
        for data in iter(lambda:stream.read(1024*1024),b''):
            h.update(data)
    assert h.hexdigest()==sha

def reopen(root,client,bucket,key,head,result):
    assert result['sha']==PIN and result['size']==550256672 and result['pending']==42 and result['bound']==0
    assert len(result['missing'])==42 and all(x['category']=='article_progress_identity_mismatch' and x['requests']=={'body_pending':1} for x in result['missing'])
    ctx=read_json(root/'context.json')
    original='9b1c9ec17127a43719cfc2fc44cc4785a71f40b2'
    assert ctx['source_execution_sha']==ctx['handoff_execution_sha']==original
    plan=load_plan(client,bucket,'47373798788','261204',original)
    assert read_json(root/'progressive_plan.json')==plan and ctx['progressive_plan_sha256']==plan['plan_sha256']
    prefix=progressive_prefix('47373798788','261204')+'/'
    listing=client.list_objects_v2(Bucket=bucket,Prefix=prefix)
    assert not listing.get('IsTruncated')
    names={x['Key'][len(prefix):] for x in listing['Contents']}
    assert names <= {'plan.json','publisher.json'}
    listing=client.list_objects_v2(Bucket=bucket,Prefix=key.rsplit('/',1)[0]+'/')
    assert not listing.get('IsTruncated') and [x['Key'] for x in listing['Contents']]==[key]
    articles=root/'articles'
    metadata=read_json(articles/PROVENANCE)
    validate_source_evidence(articles,metadata)
    assert len(metadata['sources'])==42 and not (articles/'article_recovery_receipt.json').exists()
    for src in metadata['sources']:
        name=src['directory']
        path=articles/name
        assert not (path/'wechat_article.md').exists()
        d=root/'generation-progress'/name
        state=read_json(d/RECEIPT)
        ident=state['identity']
        for k in ('source_run_id','source_handoff_run_id','source_kind','manifest_sha256','source_receipt_sha256'):
            assert ident[k]==ctx[k]
        assert ident['directory']==name and ident['source_sha256']==src['source_markdown_sha256']
        assert ident['provenance_sha256']==digest(encoded(src['provenance']))
        obs=object.__new__(Progress)
        obs.directory,obs.path,obs.identity=d,d/RECEIPT,ident
        entry,=obs._load()['requests']
        assert entry['kind']=='body' and entry['state']=='pending' and not (d/entry['response_path']).exists()
        assert digest((path/'prompt_for_wechat.md').read_bytes())==entry['prompt_sha256']
    result['verified_empty']=42
    fresh=root.parent/'fresh'
    fresh.mkdir()
    for name in ('context.json','progressive_plan.json'):
        shutil.copyfile(root/name,fresh/name)
    archive=root.parent/'fresh.tar.gz'
    count,size,sha=create_archive(fresh,archive)
    assert count==2
    if os.environ.get('APPLY_PIN')!=PIN:
        return
    backup=f'_private-workflow-handoff/xhs-recovery-backup/47373798788/261204/{PIN}.tar.gz'
    existing=client.list_objects_v2(Bucket=bucket,Prefix=backup)
    if not existing.get('Contents'):
        client.copy_object(Bucket=bucket,Key=backup,CopySource={'Bucket':bucket,'Key':key},CopySourceIfMatch=head['ETag'])
    verify_copy(client,bucket,backup,PIN)
    result['backup_verified']=True
    client.put_object(Bucket=bucket,Key=key,IfMatch=head['ETag'],Body=archive.read_bytes(),ContentType='application/gzip',Metadata={'sha256':sha,'file-count':str(count)})
    verify_copy(client,bucket,key,sha)
    result['reopened']=42
    result['fresh_sha']=sha
