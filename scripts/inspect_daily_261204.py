"""One read-only inspection of the bound Daily generation checkpoint."""
import json, os, re, sys, tempfile, contextlib, collections
from pathlib import Path
from inspect_recovered_article_generation import diagnostic, build_client, exact_head, ReadOnlyClient, download_directory, CATEGORIES
from recovered_article_delivery import api, jobs
from recover_report_articles import usable_article, PROVENANCE
from article_generation_progress import RECEIPT
repo = 'yt-feng/rpt_edit'
daily, run = '47373798788','47474477010'
manifest = '98ba980b60c98fab819081b9ed30b03b93865431031bf6515d9507751eb9cda5'
def read(path):
    return json.loads(path.read_bytes()) if path.is_file() else {}
def inspect(root):
    assert os.environ['GITHUB_REPOSITORY']==repo and os.environ['GITHUB_ACTOR']=='yt-feng'
    assert os.environ['DAILY_RUN_ID']==daily and os.environ['GENERATION_RUN_ID']==run
    r = api(repo,run)
    assert r['head_sha']=='ec18972d03ac5f28cf8383ed717bf2410826c5fc' and r['conclusion']=='failure' and r['run_attempt']==1
    rows = jobs(repo,run)['jobs']
    assert {x['name']:x['conclusion'] for x in rows}=={'generate':'failure','deliver':'skipped','publish':'skipped'}
    job = next(x for x in rows if x['id']==145530570145)
    assert any(x['name']=='Save generation progress even after interruption' and x['conclusion']=='success' for x in job['steps'])
    client,bucket = build_client(),os.environ['R2_BUCKET']
    key = f'_private-workflow-handoff/xhs-recovery/{daily}/261204/{manifest}/generation.tar.gz'
    head=client.head_object(Bucket=bucket,Key=key)
    download_directory(key,root,client=ReadOnlyClient(client,head,archive_limit=2*1024**3,expanded_limit=4*1024**3),bucket=bucket)
    ctx=read(root/'context.json')
    assert ctx['source_run_id']==daily and ctx['manifest_sha256']==manifest and ctx['source_kind']=='mineru-recovery' and ctx['expected_articles']==42
    articles=root/'articles'
    log=(root/'private-diagnostics/private-generation.log').read_text(errors='replace')
    result={'diagnosis':diagnostic(log,{}),'bound':0,'pending':0,'missing':[],'size':head['ContentLength'],'sha':head['Metadata']['sha256']}
    for i,src in enumerate(read(articles/PROVENANCE)['sources'],1):
        name=src['directory']
        path=articles/name
        state=read(root/'generation-progress'/name/RECEIPT)
        requests=collections.Counter((x['kind']+'_'+x['state']) for x in state.get('requests',[]))
        result['pending']+=sum(n for k,n in requests.items() if k.endswith('_pending'))
        if usable_article(path):
            result['bound']+=1
            continue
        error=read(root/f'private-diagnostics/article-failures/ordinal_{i:04d}.json')
        trace=error.get('private_traceback','')
        sites=[(f,n) for f,n in re.findall(r'File "[^"]*/([a-z_]+\.py)", line (\d+)',trace) if (Path('scripts')/f).is_file()]
        result['missing'].append(dict(i=i,source_name_hash=__import__('hashlib').sha256(read(path/'status.json').get('original_filename','').encode()).hexdigest(),requests=requests,sites=sites,category=error.get('category') if error.get('category') in CATEGORIES else None,**diagnostic(trace,read(path/'status.json'))))
    from reopen_daily_261204 import reopen
    reopen(root,client,bucket,key,head,result)
    return result
try:
    with tempfile.TemporaryDirectory() as d, open(os.devnull,'w') as sink, contextlib.redirect_stdout(sink),contextlib.redirect_stderr(sink):
        result=inspect(Path(d)/'snapshot')
except Exception as e:
    import traceback
    print(type(e).__name__,[(Path(x.filename).name,x.lineno) for x in traceback.extract_tb(e.__traceback__) if (Path('scripts')/Path(x.filename).name).exists()],getattr(e,'response',{}).get('Error',{}).get('Code')))
    sys.exit(1)
Path(sys.argv[1]).write_text(json.dumps(result,indent=2))
print(result['bound'],result['pending'],len(result['missing']))
