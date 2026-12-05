"""One-off December 5 approved note removal. No creation or publication of drafts."""
import argparse, base64, html, json, re, time
from pathlib import Path
from collections import Counter
import requests
import repair_wechat_copy_261204 as r
import wechat_regroup_cover as c
from regroup_wechat_drafts import canonical_image_content
from push_portal_translated_to_wechat_drafts import wechat_content_images, wechat_cover_crop_contract_check
from wechat_article_quality import TRANSLATION_PROCESS_TAG_RE

# Only text nodes, never attributes, images, surrounding wording or factual attribution.
NOTE = re.compile(r'^\s*(?:部分内容保留原文|部分引用原文|【部分引用原文】|【部分内容保留原文】)[。.]?\s*$')
def clean(body):
    def block(m):
        return '' if NOTE.fullmatch(html.unescape(m[2])) else m[0]
    simple = re.sub(r'(<(?:blockquote|p)\b[^>]*>)([^<>]*)(</(?:blockquote|p)>)',block,body,flags=re.I)
    parts = re.split(r'(<[^>]*>)',simple)
    for i in range(0,len(parts),2):
        parts[i] = '' if NOTE.fullmatch(html.unescape(parts[i])) else TRANSLATION_PROCESS_TAG_RE.sub('',parts[i])
    result = ''.join(parts)
    r.require(wechat_content_images(result)==wechat_content_images(body),'images_changed')
    return result

def proof(s,a):
    data=c.live_bytes(s,a['thumb_url'],30)
    return dict(c.image_proof(data),data=base64.b64encode(data).decode(),status='not_started',media_id='')
def read(s,t,m):
    return r.draft_news_items(r.get_draft(s,t,m,30))
def snap(group):
    return r.fingerprint([r.group_snapshot(group),[x.get('thumb_url','').split('?')[0] for x in group]])
def check(s,group,before,i,p,pic):
    a=group[i]
    flags=dict(
        siblings=len(group)==len(before) and snap(group[:i]+group[i+1:])==snap(before[:i]+before[i+1:]),
        fields=all(a.get(k)==before[i].get(k) for k in ('title','digest','author','content_source_url','need_open_comment','only_fans_can_comment','show_cover_pic','article_type')),
        crop=wechat_cover_crop_contract_check(a,p)['matches'] and a.get('cover_info')==before[i].get('cover_info'),
        body=canonical_image_content(a['content'])==canonical_image_content(p['content']),
        visible=r.visible_wechat_content_text(a['content'])==r.visible_wechat_content_text(p['content']),
        images=wechat_content_images(a['content'])==wechat_content_images(p['content']),
        cover=c.same_image(pic,proof(s,a)))
    return flags
def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--apply-plan',default='')
    args=parser.parse_args()
    out=dict(mode='apply' if args.apply_plan else 'preview',articles=[])
    def save():
        out['counts']=dict(Counter(x['status'] for x in out['articles']))
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(json.dumps(out,indent=2))
    try:
        s=requests.Session()
        ops=[]
        for account,(appid,secret) in sorted(r.all_account_credentials().items()):
            t=r.get_stable_access_token(s,appid,secret,30)
            for g in r.read_complete_draft_catalog(s,t,30,request_attempts=2):
                m=g['media_id']
                if not any(clean(a['content'])!=a['content'] or '部分内容保留原文' in r.visible_wechat_content_text(a['content']) for a in r.draft_news_items(g)):continue
                group=read(s,t,m)
                for i,a in enumerate(group):
                    body=clean(a['content'])
                    if body==a['content'] and '部分内容保留原文' not in r.visible_wechat_content_text(body):continue
                    key=r.fingerprint([account,m,i,a['title']])
                    row=dict(account=account,key=key,status='held',original=snap(group),cleaned=r.fingerprint(body),index=i)
                    out['articles'].append(row)
                    if body==a['content'] or '部分内容保留原文' in r.visible_wechat_content_text(body):continue
                    try:
                        pic=proof(s,a)
                        media=a.get('thumb_media_id')
                        if media:
                            if not c.same_image(pic,c.material_proof(s,t,media,30)):
                                row['status']='cover_material_differs'
                                continue
                            pic.update(status='verified',media_id=media)
                        p,=r.writable_articles({'news_item':[dict(a,thumb_media_id=media or 'preview')]})
                        p['content']=body
                        row.update(status='ready',cover=pic['sha256'],material=bool(media),format=pic['format'])
                        ops.append((row,t,m,i,p,pic))
                    except Exception as exc:
                        row['reason']=type(exc).__name__
        out['plan_sha256']=r.fingerprint(sorted(out['articles'],key=lambda a:a['key']))
        save()
        if not args.apply_plan:return 0
        r.require(args.apply_plan==out['plan_sha256'] and len(ops)<=19,'changed_plan')
        latest={}
        for row,t,m,i,p,pic in ops:
            before=read(s,t,m)
            r.require(snap(before)==latest.get(m,row['original']),'changed_group')
            r.require(c.same_image(pic,proof(s,before[i])),'changed_cover')
            def checkpoint():
                row['material_status']=pic['status']
                save()
            c.ensure_material(pic,s,t,30,checkpoint)
            p['thumb_media_id']=pic['media_id']
            r.require(snap(read(s,t,m))==snap(before),'changed_before_write')
            row['status']='pending_readback'
            save()
            try:
                resp=r.post_wechat_json(s,'https://api.weixin.qq.com/cgi-bin/draft/update?access_token='+t,
                    dict(media_id=m,index=i,articles=p),30,max_attempts=1)
                row['api_code']=resp.json().get('errcode')
            except Exception as exc:row['post_error']=type(exc).__name__
            for n in range(3):
                group=read(s,t,m)
                row['checks']=check(s,group,before,i,p,pic)
                save()
                if all(row['checks'].values()):break
                time.sleep(2)
            r.require(all(row['checks'].values()),'readback_differs')
            latest[m]=snap(group)
            row['status']='verified'
            save()
    except Exception as exc:
        out['error']=type(exc).__name__
        if isinstance(exc,ValueError) and re.fullmatch('[a-z_]{1,60}',str(exc)):out['reason']=str(exc)
        save()
        return 1
    return 0
if __name__=='__main__':raise SystemExit(main())
