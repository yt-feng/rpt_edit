"""One read-only inspection of the bound Daily generation checkpoint."""
import json, os, re, sys, tempfile, contextlib, collections
from pathlib import Path
from inspect_recovered_article_generation import diagnostic, build_client, exact_head, ReadOnlyClient, download_directory, CATEGORIES
from recovered_article_delivery import api, jobs
from recover_report_articles import usable_article, PROVENANCE
from article_generation_progress import RECEIPT
repo = 'yt-feng/rpt_edit'
daily, run = '47373798788',os.environ['GENERATION_RUN_ID']
manifest = '98ba980b60c98fab819081b9ed30b03b93865431031bf6515d9507751eb9cda5'
def read(path):
    return json.loads(path.read_bytes()) if path.is_file() else {}
def inspect(root):
    assert os.environ['GITHUB_REPOSITORY']==repo and os.environ['GITHUB_ACTOR']=='yt-feng'
    assert os.environ['DAILY_RUN_ID']==daily and os.environ['GENERATION_RUN_ID']==run
    r = api(repo,run)
    assert r['path']=='.github/workflows/recover-report-article-delivery.yml' and r['head_branch']=='main'
    assert r['display_title']=='Recover report articles 261204 from Daily 47373798788'
    assert r['actor']['login']=='yt-feng'
    client,bucket = build_client(),os.environ['R2_BUCKET']
    if run == '47510656225':
        from progressive_wechat_delivery import load_plan,restore_group,group_directory,verified_drafts_by_account
        plan=load_plan(client,bucket,daily,'261204','9b1c9ec17127a43719cfc2fc44cc4785a71f40b2',manifest)
        rows=[]
        for group in plan['groups']:
            d=group_directory(root,plan,group)
            saved=restore_group(plan,group,d,client,bucket)
            summary=read(d/'wechat_draft_summary.json')
            prepared=read(d/'progressive_prepared.json').get('articles',{})
            flagged=sum(bool(re.search(r'部分引用原文|portal[ _-]*suite',str(a.get('title',''))+' '+re.sub('<[^>]*>','',str(a.get('content',''))),re.I)) for a in prepared.values())
            ids=read(d/'progressive_sources.json')
            excluded=[]
            for item in summary.get('skipped_title_policy',[]):
                sid=ids[Path(item['report_dir']).name]
                ordinal=next(i for i,x in enumerate(plan['sources'],1) if x['source_id']==sid)
                reason=str(item.get('hard_block_reason',''))
                excluded.append(dict(ordinal=ordinal,source_hash=__import__('hashlib').sha256(str(item.get('source_report_name','')).encode()).hexdigest(),field=item['matched_title_field'],reason=reason if re.fullmatch(r'[a-zA-Z_0-9: -]{1,90}',reason) else 'other'))
            rows.append(dict(skips=excluded,expected=len(group['source_ids']),prepared=len(prepared),flagged=flagged,complete=saved['complete'],verified=verified_drafts_by_account(summary.get('drafts',[])),articles=len(summary.get('articles',[])),excluded=len(summary.get('skipped_title_policy',[]))))
        return dict(groups=rows)
    key = f'_private-workflow-handoff/xhs-recovery/{daily}/261204/{manifest}/generation.tar.gz'
    for attempt in range(3):
        head=client.head_object(Bucket=bucket,Key=key)
        try:
            download_directory(key,root,client=ReadOnlyClient(client,head,archive_limit=2*1024**3,expanded_limit=4*1024**3),bucket=bucket)
            break
        except Exception:
            if attempt==2 or client.head_object(Bucket=bucket,Key=key)['ETag']==head['ETag']:
                raise
    ctx=read(root/'context.json')
    assert ctx['source_run_id']==daily and ctx['manifest_sha256']==manifest and ctx['source_kind']=='mineru-recovery' and ctx['expected_articles']==42
    articles=root/'articles'
    log_path=root/'private-diagnostics/private-generation.log'
    log=log_path.read_text(errors='replace') if log_path.exists() else ''
    result={'generation_run':run,'body_responses':0,'diagnosis':diagnostic(log,{}),'bound':0,'pending':0,'missing':[],'size':head['ContentLength'],'sha':head['Metadata']['sha256']}
    for i,src in enumerate(read(articles/PROVENANCE).get('sources',[]),1):
        name=src['directory']
        path=articles/name
        state=read(root/'generation-progress'/name/RECEIPT)
        requests=collections.Counter((x['kind']+'_'+x['state']) for x in state.get('requests',[]))
        result['pending']+=sum(n for k,n in requests.items() if k.endswith('_pending'))
        result['body_responses']+=requests['body_complete']
        if not state: continue
        if usable_article(path):
            result['bound']+=1
            continue
        error=read(root/f'private-diagnostics/article-failures/ordinal_{i:04d}.json')
        trace=error.get('private_traceback','')
        sites=[(f,n) for f,n in re.findall(r'File "[^"]*/([a-z_]+\.py)", line (\d+)',trace) if (Path('scripts')/f).is_file()]
        result['missing'].append(dict(i=i,source_name_hash=__import__('hashlib').sha256(read(path/'status.json').get('original_filename','').encode()).hexdigest(),requests=requests,sites=sites,category=error.get('category') if error.get('category') in CATEGORIES else None,**diagnostic(trace,read(path/'status.json'))))
    return result
try:
    with tempfile.TemporaryDirectory() as d, open(os.devnull,'w') as sink, contextlib.redirect_stdout(sink),contextlib.redirect_stderr(sink):
        result=inspect(Path(d)/'snapshot')
except Exception as e:
    import traceback
    print(type(e).__name__,[x.lineno for x in traceback.extract_tb(e.__traceback__) if x.filename==__file__])
    sys.exit(1)
Path(sys.argv[1]).write_text(json.dumps(result,indent=2))
print('Inspection complete')
