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

APPROVED = {'57ee28c63eb6f8cccc6a7d71e25afd6ad2a5b6d477f9a8c2c4f96e78cdcc7e95': ['35eee871487d2fa2e64d2901e4b02306bd47950c5b5d562c9c3c0ac9e7c1c461', 'c053f24315b3f7526896cd62849b7dfb16ac105ef4e2f627085e638c417baa77', 'd263cb24c311b15017e1987923986357e8a5c97a074cf3c2515729bbac2ab81f'], '93f54874e1d2ec7dd782cdc40c725e924a1d4abee70c8bb016f65eda0a86f0df': ['4b33605c7acbf1c7d78334fb5acf90acbe1a87cabddccad1466374221c8be433', '278761d2867394f5e3a434e3135a60794d67ec5ff16a4b2ac51ce200fb9a1cdc', 'aae8bde201cd5b495cc55549d7f727fd3e0f91542ea516d8c0f6a9284b354157'], '68c6ac49f0d2acde3b4057e2c329a786d77edd827a1a99f1510674d7c0bda36d': ['877e82d1963c91fda98a6089d97391f26418a9ef876dd0927c47c260edd49ad4', 'eb36a3b10b82f2d52119e066a649b30518fd4102162fc841be8999e9a46a3817', 'fa3b1373035ceb66c96f1972d62d876401bf29297eec5da3407b0c11e6631d11'], '0e549e34b5a54c9f71b8327ad4c9e9d99ec7a81f7fd6ea8e3cc22c3e4bc29ead': ['cf08909b247b1c056687e245d4537480fa1e84ac4cff802c905f9da63d11ca51', '91c4e59dd1af9db06e581e408df67ba93263b7ece35b702e8dcb056acaddc925', '47e03e55c2b1a6f75f8e9e6147af1b86c9e7293efaf858a420f83db90d71b7b2'], 'acd0ab051aa1a1b9acc686ff17aeb40005be984ed6432565f9f74d05aabceaa8': ['b1f80e55078d8fbee825fb07ba5db7ecd627ffa1732f5bea15c4396966cd5f55', '6c7302dd7be00e370df6543a5d770cf399468db1e363168dfc7f74ca08699ec9', '019c6bf24fdae4a6391298cd275fdc232a51d717c6a7958d085aff400aa5a5a4'], 'd27fbfdc6e789fbf75db8ae275bab0d5882452b79d4fe4463b49076917e0c108': ['4fd6235138f4abcb90906f24264ddf44dd6ed6e251aa00e74a5848bbccc76a46', '8eda620dfe5dd47fab190b9209aeddd080e2d4c0ea3d61293f14e0627b759d9c', 'ce48de53385ffb487630911cc0cbffd3fb404ef7a1a0a9daa3ecd765195d7b32'], '7d30f99ac87f02862b941b99f23f2c52c34157442b8627a09ae551111e2fd406': ['46e24d63507f0dfaac45cb9c2037725285bf6c512abb40ea5970be969a46aff5', '1e553bc681c8beb45314b6ab8aa14fd323f7c1b937a928accaf32d7c9d5d635b', '755fe815abd7b46fd7c71083cd1496acf33c4492a98f33d0cb1cb6f6811b15b0'], '0aa051a32b9199425d04568e031b1f7f8043067a9fab4f1722930a9da8c26df7': ['a8fd0a6ebfc793eeb39100ec26b57d1d1e5e5ab72a818a7add84fed0609aae7d', '959082873b9c1281da47ae7ce6b6b348c58b431c0b9bc1078932fe724f77f04d', 'd04e4dd1f614964c990c2d7a1218a8f24ed1dfb13009219c64754067c6a8fbef'], 'f453f4420351f9a25dfa081f3b3ffff49fe38bbd8f5e524f24a75c0129f21a55': ['4ae9c4c0606e222c535f19cbbfa8e0289b1c6a813cebbf006352c67a35b66430', 'd87a7f8a80078288a10f7317c416b0b09ac182ae5bef869e1c79a6f0ebe363db', '93c9a136a1029fb4ca210cc300b848f8d434f27e7b56a54b4f08f5a73f9cb988'], '2e54b882d2c6dc04cc877cc2ead4e35faef8b8dcd0abf783f3823e45411c4f65': ['ba47a7bf5a6d71255fa81bb8464f3f239f640204c9d2a5bc25201f71a9e1fb46', None, '60ff8504ca8fe61f0b3dd377d1014a42f908c8bb1ddb60c94bde7dea9392485a'], 'a28ee415be210c3900353f8358fa246df5c7732ad8de1c4acaa1cc62b9e95d6e': ['53b6a24752f373f5cb37af9e577206db4615925a81657bb7bfea7b11c8163824', 'd42784e895974af529679b5faccf657ec9405d6ec0d583ed55cc903eb78debe5', 'caf433b8c158c953dc84c8a560963313748cc87426aff1a8858a35940f609da6'], '6b20691af54de7623fe190248120b25b6fb585f2ab8d10d596577f2cae47633f': ['fb8e912c8a30a89fecd8af9452c859da1ea4e13fc95ab859319e05f4cff64890', '3f5ecf56292839aac6f4ef0669d65e05037c7149766ce47af5e10aba9f4d7b74', 'd0c01a60908e2ad1ea83a64f4647280913a564f54ef1c12972eab236830375d8'], 'ad81222b74dd53910789c5060ff3e1da1015b57c897fced8a30aa33c8d5f34e6': ['475d4bb4d5e90da4c0fc87f16d940934528910d999f7e57744a99b1cda214333', '945eaf64062c7f06f82a66bdb401324b92b1e7a84546f134e54b6c51fe051e42', 'b00259d405b3af71494599150109a52bdbc8dc0cdfbba06e5a00a0d3163e3871'], '240f5073d14ffc1a5dfbc5165f268ce11005ffb3587445a471d70198983fe732': ['c2788d3fdb7f87ce4458540ad201360c44eed2be8b2371d6b00177ccf026bd6f', '897336f8476d1a3dc3c4ec5227e533e408b78506a0172cf665dcfb16369a3487', '4a71fa51692ae9d2c5848614890084a176d99148b4275ffd5dd52358fd3c167f'], '1a86ff4728c7c47d2a9d9a798b3d7835df31ad436ded8183b179aa04b8abf251': ['4563042dcb4878e4593eeb0dc612f4530828b8a8ec59fd417718ef4c1ee52baf', 'c233ed5cf07c7655d37f07ef6328f52a60cad56f0b1f068b4fe9eda593681de4', 'c9c80011eaac982f740dbade6c818be3d65534e75e86bed3b2b558fd1c44c53b'], '38fd53b78322deb159fe9988fb70e0a5a25fd9ab914a45cc141b61d5daf9b225': ['9d29f18e9e1833362a948a248078050f207ee283f88eb4a7bfe075207b03aa5b', 'b10b47298a3988cd6550c5d34d14d1c21e0b8ff49bd975148c55b4190d8446a5', '1c2a5e37cf02c4083435012db37be795d3abe977e96e002b9ce7e299f267efd8'], 'c7d736c027f1c3cf2dab027c0e33bbc3f3ce1b4ef40592c72911d8442a8a5ebc': ['7b56d689007ab69073e3465ce6a9917204335f869bdfda23655ce405a85c9756', None, 'ccbf7832e57d36f3008ae87b71b8a4e0e227122f6f2c5fb6b3d7508b04e24b9e'], '6a4fb68db4a5e2b47ae8d995ec6c3f55478d68867761aec18215fb2b18bdfc08': ['5b946d69e3cc635ce24c356224508d23607c44e4ee0b16f45a8303d8a2aaad5e', None, 'f7cffa63683bacb83724448c8fd0411c8d35e0efd025f7f3600be1709e1bf6c0'], '74675e96efec2ad9400af8650afbc7738678aba1aaadb1fdd6d0dbca58a390d3': ['2c8aafdfc68a453e3db5ef797bcfc455cd9f36843e438543e1295c6663ae2722', None, 'aecf417bd773bb2b2ad77d0796004fec896f07d3205544baf28354dc78b062bb']}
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
def compare_crop(s,t,media,live,path):
    import io
    from PIL import Image,ImageChops,ImageStat
    with s.post(c.MATERIAL_API+'get_material',params={'access_token':t},json={'media_id':media},
                timeout=30,stream=True,allow_redirects=False) as response:
        original=c.response_bytes(response)
    view=Image.open(io.BytesIO(base64.b64decode(live['data']))).convert('RGB')
    rect={(1200,510):(0,82,1200,592),(675,675):(262,0,937,675)}[view.size]
    def error(data):
        image=Image.open(io.BytesIO(data)).convert('RGB')
        r.require(image.size==(1200,675),'unexpected_dimensions')
        candidates=[]
        for x in range(-1,2):
            for y in range(-1,2):
                left,top,right,bottom=rect
                box=(left+x,top+y,right+x,bottom+y)
                diff=ImageChops.difference(view,image.crop(box).resize(view.size))
                stats=ImageStat.Stat(diff)
                # Test spatial agreement independently of one-pixel rounding
                # at sharp edges and JPEG recompression on the display CDN.
                small=ImageStat.Stat(ImageChops.difference(view.resize((96,64)),image.crop(box).resize((96,64))))
                candidates.append((round(max(stats.mean),3),round(max(stats.rms),3),round(max(small.rms),3)))
        return min(candidates)
    return [error(original),error(path.read_bytes())]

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
        root=Path('_wechat_copy_source')
        sources=r.source_articles(root)
        summary=json.loads(next(root.rglob('wechat_draft_summary.json')).read_bytes())
        assets={r.REVIEWED_TITLES[Path(meta['report_dir']).name.rsplit('_',1)[-1]]:next(root.rglob(Path(meta['cover_image']).name)) for meta in summary['articles']}
        for account,(appid,secret) in sorted(r.all_account_credentials().items()):
            t=r.get_stable_access_token(s,appid,secret,30)
            for g in r.read_complete_draft_catalog(s,t,30,request_attempts=2):
                m=g['media_id']
                if not any(r.fingerprint([account,m,i,a['title']]) in APPROVED for i,a in enumerate(r.draft_news_items(g))):continue
                group=read(s,t,m)
                for i,a in enumerate(group):
                    body=clean(a['content'])

                    key=r.fingerprint([account,m,i,a['title']])
                    if key not in APPROVED:continue
                    row=dict(account=account,key=key,status='held',original=snap(group),cleaned=r.fingerprint(body),index=i)
                    out['articles'].append(row)
                    expected,material_hash,cover_hash=APPROVED[key]
                    if '部分内容保留原文' in r.visible_wechat_content_text(body):continue
                    if body==a['content']:
                        mat=c.material_proof(s,t,a['thumb_media_id'],30) if a.get('thumb_media_id') else None
                        row.update(status='already_clean',exact_body=r.fingerprint(body)==expected,
                                   original_material=bool(mat and material_hash and mat['sha256']==material_hash))
                        continue
                    if material_hash:
                        # The first article has already been refused. Check the next
                        # approved article separately and stop on a group lock.
                        if account!='pankou' or i<2:
                            row['status']='previously_refused'
                            continue
                        if r.fingerprint(body)!=expected:continue
                        media=a.get('thumb_media_id')
                        if not media or c.material_proof(s,t,media,30)['sha256']!=material_hash:continue
                        pic=proof(s,a)
                        if pic['sha256']!=cover_hash:continue
                        pic.update(status='existing',media_id=media)
                        p,=r.writable_articles({'news_item':[a]})
                        p['content']=body
                        row.update(status='ready',material=True,original_material=material_hash)
                        ops.append((row,t,m,i,p,pic))
                        continue
                    if r.fingerprint(body)!=expected:continue
                    try:
                        pic=proof(s,a)
                        if pic['sha256']!=cover_hash:continue
                        matches=[(old,title) for old,_,title in sources[account] if r.same_copy(dict(a,thumb_media_id=old['thumb_media_id']),old)]
                        r.require(len(matches)==1,'source_mismatch')
                        old,title=matches[0]
                        media=old['thumb_media_id']
                        row['errors']=compare_crop(s,t,media,pic,assets[title])
                        if any(mean>5 or rms>16 or spatial>5 for mean,rms,spatial in row['errors']):
                            row['status']='crop_unverified'
                            continue
                        row['original_material']=c.material_proof(s,t,media,30)['sha256']
                        pic.update(status='existing',media_id=media)
                        p,=r.writable_articles({'news_item':[dict(a,thumb_media_id=media)]})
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
        locked=set()
        for row,t,m,i,p,pic in sorted(ops,key=lambda op:not op[0]['material']):
            if m in locked:
                row["status"]="same_locked_group"
                save()
                continue
            before=read(s,t,m)
            r.require(snap(before)==latest.get(m,row['original']),'changed_group')
            r.require(c.same_image(pic,proof(s,before[i])),'changed_cover')
            r.require(c.material_proof(s,t,pic['media_id'],30)['sha256']==row['original_material'],'material_changed')
            p['thumb_media_id']=pic['media_id']
            r.require(snap(read(s,t,m))==snap(before),'changed_before_write')
            row['status']='pending_readback'
            save()
            try:
                resp=r.post_wechat_json(s,'https://api.weixin.qq.com/cgi-bin/draft/update?access_token='+t,
                    dict(media_id=m,index=i,articles=p),30,max_attempts=1)
                row['api_code']=resp.json().get('errcode')
                msg=str(json.loads(resp.content).get('errmsg','')).lower().split(' rid:')[0]
                row['known_lock']=any(x in msg for x in ('定时发布中','定时群发','定时发送','scheduled','timing'))
                row['scheduled']=row['api_code']==53407 and any(x in msg for x in ('定时','schedul','timing','timer','timed','time send'))
                row['reason_terms']=[x for x in ('发布','修改','删除','群发','发送','定时','publish','send','modify','delete','mass','draft','lock','schedule','timing','timer','sending','broadcast') if x in msg]
            except Exception as exc:row['post_error']=type(exc).__name__
            if row.get('api_code')==53407:
                r.require(snap(read(s,t,m))==snap(before),'unexpected_change')
                locked.add(m)
                row['status']='scheduled_locked' if row.get('scheduled') else 'refused_53407'
                save()
                continue
            for n in range(3):
                group=read(s,t,m)
                row['checks']=check(s,group,before,i,p,pic)
                row['checks']['material_id']=group[i].get('thumb_media_id')==p['thumb_media_id']
                # WeChat regenerates its display JPEG on update. Verify the permanent
                # image itself and crop separately from the display rendition.
                row['same_display_pixels']=row['checks'].pop('cover')
                stored=c.material_proof(s,t,p['thumb_media_id'],30)
                row['checks']['cover_original']=bool(stored and (stored['sha256']==row['original_material'] if row.get('original_material') else c.same_image(pic,stored)))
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
