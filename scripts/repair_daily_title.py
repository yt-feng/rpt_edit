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

PIN='4859b496f493bba9145c92f84790f666d311c3016f95a412cad7edfca438ecc8'
def repair(root,client,bucket,key,head,result):
    from revalidate_saved_article_titles import select_title, replace_h1, bind_generated_article
    from recover_report_articles import usable_article, write_json
    assert __debug__ and result['sha']==PIN and result['bound']==41 and result['pending']==0 and result['body_responses']==42
    assert [x['i'] for x in result['missing']]==[3]
    articles=root/'articles'
    meta=read_json(articles/PROVENANCE)
    validate_source_evidence(articles,meta)
    src=meta['sources'][2]
    d=articles/src['directory']
    st=read_json(d/'status.json')
    assert digest(st['original_filename'].encode())=='dddcaac8f16d392352c3a2a2b814327b28384e07fc94f5904fe13dbfe4d7510c'
    p=d/'wechat_article.md'
    old=p.read_bytes()
    inst=st.get('institution_name') or '伯恩斯坦'
    for core in ['四季度存储价格环比涨约10%，2027年NAND前景仍有变数','存储价格四季度环比上涨约10%，明年NAND走势仍有变数','四季度存储价格环比上涨约10%，2027年NAND价格走势仍有变数','存储价格上涨，2027年NAND市场仍有变数']:
        title,decision=select_title(st,old.decode(),[[inst+'：'+core]],original_source=(d/'source_ocr.md').read_text(),source_sha256=src['source_markdown_sha256'])
        if title: break
    assert title
    decision['candidate_origin']='editorial_filename_translation'
    st.update(wechat_title=title,wechat_title_decision=decision)
    for k in ('wechat_title_stock_language_sanitized','wechat_title_neutralization_changes'): st.pop(k,None)
    p.write_bytes(replace_h1(old,title))
    assert replace_h1(p.read_bytes())==replace_h1(old)
    assert bind_generated_article(d,st)
    write_json(d/'status.json',st)
    assert len(meta['sources'])==42 and all(usable_article(articles/s['directory']) for s in meta['sources'])
    result.update(validated=42,title=title)
    if os.environ.get('APPLY_PIN')!=PIN: return
    backup=f'_private-workflow-handoff/xhs-recovery-backup/47373798788/261204/{PIN}.tar.gz'
    if not client.list_objects_v2(Bucket=bucket,Prefix=backup).get('Contents'):
        client.copy_object(Bucket=bucket,Key=backup,CopySource={'Bucket':bucket,'Key':key},CopySourceIfMatch=head['ETag'])
    verify_copy(client,bucket,backup,PIN)
    archive=root.parent/'updated.tar.gz'
    count,size,sha=create_archive(root,archive)
    with archive.open('rb') as stream:
        client.put_object(Bucket=bucket,Key=key,IfMatch=head['ETag'],Body=stream,ContentType='application/gzip',Metadata={'sha256':sha,'file-count':str(count)})
    verify_copy(client,bucket,key,sha)
    result.update(saved=sha)
