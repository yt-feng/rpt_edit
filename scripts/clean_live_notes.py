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

APPROVED = ['0aa051a32b9199425d04568e031b1f7f8043067a9fab4f1722930a9da8c26df7', '0e549e34b5a54c9f71b8327ad4c9e9d99ec7a81f7fd6ea8e3cc22c3e4bc29ead', '1a86ff4728c7c47d2a9d9a798b3d7835df31ad436ded8183b179aa04b8abf251', '240f5073d14ffc1a5dfbc5165f268ce11005ffb3587445a471d70198983fe732', '2e54b882d2c6dc04cc877cc2ead4e35faef8b8dcd0abf783f3823e45411c4f65', '38fd53b78322deb159fe9988fb70e0a5a25fd9ab914a45cc141b61d5daf9b225', '57ee28c63eb6f8cccc6a7d71e25afd6ad2a5b6d477f9a8c2c4f96e78cdcc7e95', '68c6ac49f0d2acde3b4057e2c329a786d77edd827a1a99f1510674d7c0bda36d', '6a4fb68db4a5e2b47ae8d995ec6c3f55478d68867761aec18215fb2b18bdfc08', '6b20691af54de7623fe190248120b25b6fb585f2ab8d10d596577f2cae47633f', '74675e96efec2ad9400af8650afbc7738678aba1aaadb1fdd6d0dbca58a390d3', '7d30f99ac87f02862b941b99f23f2c52c34157442b8627a09ae551111e2fd406', '93f54874e1d2ec7dd782cdc40c725e924a1d4abee70c8bb016f65eda0a86f0df', 'a28ee415be210c3900353f8358fa246df5c7732ad8de1c4acaa1cc62b9e95d6e', 'acd0ab051aa1a1b9acc686ff17aeb40005be984ed6432565f9f74d05aabceaa8', 'ad81222b74dd53910789c5060ff3e1da1015b57c897fced8a30aa33c8d5f34e6', 'c7d736c027f1c3cf2dab027c0e33bbc3f3ce1b4ef40592c72911d8442a8a5ebc', 'd27fbfdc6e789fbf75db8ae275bab0d5882452b79d4fe4463b49076917e0c108', 'f453f4420351f9a25dfa081f3b3ffff49fe38bbd8f5e524f24a75c0129f21a55']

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
                    if key not in APPROVED:continue
                    row=dict(account=account,key=key,status='held',original=snap(group),cleaned=r.fingerprint(body),index=i)
                    out['articles'].append(row)
                    if body==a['content'] or '部分内容保留原文' in r.visible_wechat_content_text(body):continue
                    try:
                        pic=proof(s,a)
                        media=a.get('thumb_media_id')
                        if media:
                            # Retain the live material ID. The CDN rendition may be resized.
                            material=c.material_proof(s,t,media,30)
                            if material:
                                pic.update(status='existing',media_id=media)
                                row['original_material']=material['sha256']
                            else:
                                media=None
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
        for row,t,m,i,p,pic in sorted(ops,key=lambda op:not op[0]['material']):
            before=read(s,t,m)
            r.require(snap(before)==latest.get(m,row['original']),'changed_group')
            r.require(c.same_image(pic,proof(s,before[i])),'changed_cover')
            def checkpoint():
                row['material_status']=pic['status']
                save()
            if pic['status']=='existing':
                r.require(before[i].get('thumb_media_id')==pic['media_id'] and
                          c.material_proof(s,t,pic['media_id'],30)['sha256']==row['original_material'],'material_changed')
            else:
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
                row['checks']['material_id']=group[i].get('thumb_media_id')==p['thumb_media_id']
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
