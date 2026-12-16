"""Apply revised Terms to an existing published page while preserving its outer shell.

A full build translates new policies normally. This one-time migration preserves
unaffected published translations if a UI hotfix is used before that full build.
"""
import re

MAIN = re.compile(r'<main\b[^>]*class="shell legal-shell"[^>]*>\s*<section class="legal-panel"[^>]*>\s*(.*?)\s*</section>\s*</main>', re.S)
DESC = re.compile(r'<meta name="description" content="[^"]*">')
BLOCK = re.compile(r'<(h1|h2|p)\b([^>]*)>(.*?)</\1>', re.S)
REV = re.compile(r'\bdata-policy-revision="(\d{4}-\d{2}-\d{2})"')
# New paragraphs in the December revision. Unchanged sections keep the exact
# prior translations and their localized access-request/support links.
COPY = {
 'ko': (
 '공개 웹 정보의 수집, 검색 및 AI 분석 서비스 이용 약관입니다. 회원 권한과 제3자 자료에 대한 접근 조건을 포함합니다.',
 '최종 업데이트: 2026년 12월 16일', '정보 수집',
 '이 사이트는 웹 검색으로 공개 정보를 찾아 수집하고 정리합니다. 이용자는 한곳에서 여러 출처의 자료를 찾고 비교할 수 있습니다. 각 항목에는 제목, 발행일, 링크, 발췌문 또는 요약이 포함될 수 있습니다. 사이트를 이용하면 합법적인 개인 연구 또는 조직 내부 연구 목적으로 서비스를 사용하는 데 동의하게 됩니다.',
 'AI 요약 및 분석',
 '이 사이트는 AI를 사용해 공개 웹사이트에서 수집한 정보를 요약하고 비교·분석합니다. 예를 들어 두 출처가 발표한 수치를 비교하거나 결론이 다른 이유를 설명할 수 있습니다. 이 요약과 해석은 사이트에서 생성하며 원저자의 결론과 다를 수 있습니다.',
 'AI는 수치를 잘못 읽거나 맥락을 놓칠 수 있고, 이후에 변경된 출처에 의존할 수도 있습니다. 답변을 활용하기 전에 중요한 사실, 인용문과 날짜를 원문에서 확인하세요. 회원 기능으로 이용이 제한된 보고서를 분석할 때에도 해당 보고서의 접근 조건이 적용됩니다.',
 '원출처 및 접근 조건',
 '제3자 발행물은 원저자와 출판사의 저작물입니다. 제목이나 링크가 공개 검색되더라도 전문을 보려면 구독이나 권리자의 허가가 필요할 수 있습니다. 출처를 게재하거나 AI 요약을 제공하는 것이 원문을 복사 또는 재배포할 수 있는 허가는 아닙니다.',
 '일부 항목에는 참고 정보나 발췌문만 있습니다. 출처나 이용 조건이 변경되면 파일을 이용할 수 없게 될 수 있습니다. 출처 오류, 오래된 링크 또는 권리 관련 문제는 {support}를 통해 해당 페이지 주소와 설명을 보내 주세요.',
 '사이트 내 지원 요청', '유효한 스폰서 멤버십으로 구독 범위 내 대상 보고서를 이용할 수 있습니다. 개별 보고서에는 별도 조건이 적용될 수 있습니다.',
 '스폰서 멤버십이 만료되면 해당 멤버십에서 제공한 다운로드 권한도 종료됩니다.',
 '승인된 자료에 대한 API 접근은 신청할 수 있으며 계정에 부여된 권한이 적용됩니다.'),
 'ja': (
 '公開ウェブ情報の収集、検索、AI 分析に関する利用規約です。会員資格および第三者の資料の利用条件を含みます。',
 '最終更新日：2026年12月16日', '情報の収集と整理',
 '当サイトでは、ウェブ検索を通じて一般公開された情報を収集・整理し、複数の情報源の資料を一か所で検索・比較できるようにしています。各項目には表題、公開日、リンク、抜粋または要約が含まれる場合があります。当サイトを利用することにより、適法な個人研究または組織内の調査を目的としてサービスを利用することに同意したものとします。',
 'AI による要約と分析',
 '当サイトは AI を使って、公開ウェブサイトから収集した情報を要約し、比較・分析します。例えば、二つの情報源が示す数値を比較したり、結論の違いを説明したりします。要約と解釈は当サイトが生成するもので、原著者の結論とは異なる場合があります。',
 'AI が数値を誤読したり、文脈を見落としたり、その後に変更された情報源に依拠したりする場合があります。回答を利用する前に、重要な事実、引用、日付を原文で確認してください。会員機能で閲覧制限のあるレポートを分析する場合も、そのレポートの利用条件が適用されます。',
 '原典と利用条件',
 '第三者の出版物は、原著者および出版社の著作物です。表題やリンクを検索できても、全文の閲覧には購読または権利者の許可が必要な場合があります。情報源の掲載や AI による要約の提供は、原典の複製・再配布を許諾するものではありません。',
 '参照情報や抜粋のみの項目もあります。情報源や利用条件が変わるとファイルを利用できなくなる場合があります。出典の誤り、古いリンクまたは権利に関する問題は、該当ページの URL と内容を添えて{support}からご連絡ください。',
 'サイト内サポート窓口', '有効なスポンサー会員は、購読範囲内の対象レポートを利用できます。個別のレポートには追加の利用条件が適用される場合があります。',
 'スポンサー会員資格が終了すると、その会員資格によるダウンロード権限も終了します。',
 '承認された資料への API アクセスは申請制で、アカウントに付与された権限に従います。'),
 'ar': (
 'شروط استخدام خدمات جمع المعلومات المنشورة على الويب والبحث فيها وتحليلها بالذكاء الاصطناعي، بما في ذلك شروط العضوية والوصول إلى مواد الغير.',
 'آخر تحديث: 16 ديسمبر 2026', 'جمع المعلومات وتنظيمها',
 'يجمع الموقع المعلومات المتاحة علنًا من خلال البحث على الويب وينظّمها حتى تتمكن من العثور على مواد من مصادر مختلفة ومقارنتها في مكان واحد. قد يتضمن كل سجل عنوانًا أو تاريخ نشر أو رابطًا أو مقتطفًا أو ملخصًا. باستخدام الموقع، توافق على استخدام الخدمة لأغراض مشروعة تتعلق ببحث شخصي أو ببحث داخلي لمؤسستك.',
 'الملخصات والتحليلات بالذكاء الاصطناعي',
 'نستخدم الذكاء الاصطناعي لتلخيص المعلومات التي نجمعها من المواقع العامة ومقارنتها وتحليلها. فقد يقارن التحليل مثلًا أرقامًا أوردها مصدران أو يوضح مواضع اختلاف استنتاجاتهما. يصدر الموقع هذه الملخصات والتفسيرات وقد تختلف عن استنتاجات المؤلفين الأصليين.',
 'قد يخطئ الذكاء الاصطناعي في قراءة رقم، أو يغفل سياقًا، أو يستند إلى مصدر تغير لاحقًا. راجع الوقائع المهمة والاقتباسات والتواريخ في المنشور الأصلي قبل الاعتماد على أي إجابة. وإذا استخدمت إحدى مزايا العضوية لتحليل تقرير مقيّد، تبقى شروط الوصول إلى ذلك التقرير سارية.',
 'المصادر الأصلية وشروط الوصول',
 'تبقى منشورات الغير من أعمال مؤلفيها وناشريها الأصليين. وقد يكون العنوان أو الرابط متاحًا في نتائج البحث العامة بينما يتطلب الاطلاع على النص الكامل اشتراكًا أو إذنًا من صاحب الحقوق. إدراج المصدر أو تقديم ملخص بالذكاء الاصطناعي لا يمنح إذنًا بنسخ المنشور الأصلي أو إعادة توزيعه.',
 'تحتوي بعض السجلات على مرجع أو مقتطف فقط. وقد يتعذر الحصول على الملفات إذا تغير المصدر أو شروط الوصول إليه. للإبلاغ عن خطأ في نسبة مادة إلى مصدرها أو عن رابط قديم أو مسألة متعلقة بالحقوق، أرسل رابط الصفحة ووصف المشكلة عبر {support}.',
 'طلب الدعم داخل الموقع', 'تتيح عضوية الراعي السارية الوصول إلى التقارير المؤهلة ضمن نطاق الاشتراك. وقد تخضع بعض التقارير لشروط إضافية.',
 'عند انتهاء عضوية الراعي، تنتهي صلاحيات التنزيل التي كانت تمنحها تلك العضوية.',
 'يمكن طلب الوصول عبر واجهة برمجة التطبيقات إلى الموارد المعتمدة، ويخضع ذلك للصلاحيات الممنوحة للحساب.'),
}


def expected_match(expr, value):
    matches = list(expr.finditer(value))
    if len(matches) != 1:
        raise ValueError('Cannot identify unique Terms content in the published shell')
    return matches[0]


def apply_terms(raw, materialized, locale=''):
    before, after = raw.decode(), materialized.decode()
    new = expected_match(MAIN, after)
    rev = expected_match(REV, new[0])[1]
    prev = expected_match(MAIN, before)
    if (old_rev := REV.search(prev[0])) and old_rev[1] == rev:
        return raw  # Preserve the full builder's translated policy.
    desc = expected_match(DESC, before)
    if not locale:
        new_main, new_desc = new[0], expected_match(DESC, after)[0]
    elif old_rev and old_rev[1] == '2026-12-09' and rev == '2026-12-16':
        # December 9 pages may have localized or English fallback text. Only
        # the date and report-access paragraph changed in this revision.
        parts = list(BLOCK.finditer(prev[1]))
        source = list(BLOCK.finditer(new[1]))
        if (len(source) != 28 or [p[1] for p in parts] != [p[1] for p in source]
                or BLOCK.sub('', prev[1]).strip() or parts[1][2] != ' class="subtle"'):
            raise ValueError('Unexpected December Terms structure; use the normal publisher')
        new_main = prev[0].replace(old_rev[0], expected_match(REV, new[0])[0], 1)
        for index, wording in ((1, COPY[locale][1]), (15, COPY[locale][11])):
            block = parts[index]
            if new_main.count(block[0]) != 1:
                raise ValueError('Ambiguous translated Terms paragraph')
            new_main = new_main.replace(block[0], f'<p{block[2]}>{wording}</p>', 1)
        new_desc = desc[0]
    else:
        if rev != '2026-12-16' or old_rev:
            raise ValueError('Rebuild translated Terms with the normal publisher for the new revision')
        parts = list(BLOCK.finditer(prev[1]))
        old_shape = 'h1 p p h2 p h2 p h2 p p p p p p p p h2 p p h2 p h2 p'.split()
        if [p[1] for p in parts] != old_shape or BLOCK.sub('', prev[1]).strip():
            raise ValueError('Unexpected localized Terms structure; use the normal publisher')
        words = COPY[locale]
        inserts = [1,2,3,4,5,6,9,10,11,15,17,19]
        preserve = {0:0,7:3,8:4,12:7,13:8,14:9,16:11,18:13,20:15,21:16,22:17,23:18,24:19,25:20,26:21,27:22}
        support = f'<a class="inline-request-button" href="/{locale}/?request=support">{words[10]}</a>'
        replacements = dict(zip(inserts, [*words[1:9], words[9].format(support=support), *words[11:]], strict=True))
        source = list(BLOCK.finditer(new[1]))
        if set(replacements) | set(preserve) != set(range(len(source))):
            raise ValueError('Unexpected revised Terms structure; use the normal publisher')
        blocks = [parts[preserve[i]][0] if i in preserve else f'<{b[1]}{b[2]}>{replacements[i]}</{b[1]}>' for i,b in enumerate(source)]
        new_main = new[0].replace(new[1], '\n        '.join(blocks))
        new_desc = f'<meta name="description" content="{words[0]}">'
    return before.replace(prev[0], new_main, 1).replace(desc[0], new_desc, 1).encode()


def advance_sitemap(raw, page, revision):
    path = re.escape(page.encode())
    pattern = rb'(<loc>https?://[^/<]+/' + path + rb'</loc>\s*<lastmod>)(\d{4}-\d{2}-\d{2})(</lastmod>)'
    updated, count = re.subn(pattern, lambda m: m[1] + max(m[2], revision) + m[3], raw)
    if count != 1:
        raise ValueError('Expected one Terms date in the existing sitemap')
    return updated
