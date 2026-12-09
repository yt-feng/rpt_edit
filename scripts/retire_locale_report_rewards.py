"""Remove the retired redemption controls from already-translated account bundles.

Operate only on bounded JS/markup sections whose identifiers survive translation.
Full builds read the current app source directly and do not need this migration.
"""
import json
import re

_COPY = {
    'zh-Hans': ('免费创建账号，使用账号 AI 研究额度。全文下载以账号权益为准。', '登录后可继续研究并查看账号权益。',
                '注册成功。现在可以开始 AI 研究。', '使用账号管理研究和订阅。', '今日签到', '今日已签到', '签到成功。', '查看账号'),
    'ko': ('무료 계정으로 AI 연구를 시작하세요. 전문 다운로드는 계정 권한에 따릅니다.', '로그인하여 연구를 계속하고 계정 권한을 확인하세요.',
           '가입이 완료되었습니다. AI 연구를 시작할 수 있습니다.', '계정에서 연구와 구독을 관리하세요.', '오늘 출석하기', '오늘 출석 완료', '출석을 기록했습니다.', '계정 보기'),
    'ja': ('無料アカウントで AI リサーチを始められます。全文のダウンロードにはアカウントの閲覧権限が必要です。', 'ログインして調査を続け、アカウントの権限を確認できます。',
           '登録が完了しました。AI リサーチを始められます。', 'アカウントで調査と購読を管理できます。', '今日のチェックイン', '本日はチェックイン済み', 'チェックインしました。', 'アカウントを表示'),
    'ar': ('أنشئ حسابًا مجانيًا لبدء البحث بالذكاء الاصطناعي. يتطلب تنزيل التقرير الكامل صلاحية في حسابك.', 'سجّل الدخول لمتابعة البحث وعرض صلاحيات حسابك.',
           'اكتمل التسجيل. يمكنك الآن بدء البحث بالذكاء الاصطناعي.', 'أدر أبحاثك واشتراكك من حسابك.', 'تسجيل الحضور اليوم', 'تم تسجيل الحضور اليوم', 'تم تسجيل حضورك.', 'عرض الحساب'),
}


_GOALS = {
    'zh-Hans': ('选择一个问题，开始今天的研究。', '今日签到已完成。'),
    'ko': ('오늘 연구할 질문을 선택하세요.', '오늘 출석을 기록했습니다.'),
    'ja': ('今日調べたい問いを一つ選びましょう。', '本日のチェックインが完了しました。'),
    'ar': ('اختر سؤالًا لبحثه اليوم.', 'تم تسجيل حضورك اليوم.'),
}


def patch_bundle(body: bytes, locale: str) -> bytes:
    source = body.decode()
    old = ('async function claimReward(', 'accountRewardDailyClaim', 'accountRewardPointsClaim', '/rewards/claim')
    if not any(term in source for term in old):
        return body
    if not all(term in source for term in old):
        raise ValueError('Incomplete legacy report redemption section')
    register, login, signed, welcome, today, done, success, account = _COPY[locale]
    def quoted(value):
        return json.dumps(value, ensure_ascii=False)
    def edit(pattern, replacement, *, count=1, flags=0):
        nonlocal source
        source, hits = re.subn(pattern, lambda _match: replacement, source, flags=flags)
        if hits != count:
            raise ValueError('Unexpected locale redemption section: ' + pattern[:65])
    def cut(start, end):
        edit('^' + re.escape(start) + r'[\s\S]*?(?=^' + re.escape(end) + ')', '', flags=re.M)

    edit(r'(  function registrationNoticeText\(mode = "login"\) \{)[\s\S]*?\n  \}', '  function registrationNoticeText(mode = "login") {\n    return mode === "register" ? '+quoted(register)+' : '+quoted(login)+';\n  }')
    edit(r'  function registrationCompleteText\(\) \{[\s\S]*?\n  \}', '  function registrationCompleteText() {\n    return '+quoted(signed)+';\n  }')
    cut('    const rewardReportActions = ', '    return `')
    edit(r'(?<=id="accountWelcome" \$\{signedIn \|\| requestExpanded \? "hidden" : ""\}>)\s*[^<]*', welcome)
    edit(r'                <div>\s*<span>[^<]*</span>\s*<strong><b id="accountRewardCredits">0</b>[^<]*</strong>\s*</div>\n','')
    cut('              <p id="accountRewardProgress"', '              <button class="primary" id="accountRewardCheckin"')
    edit(r'(?<=id="accountRewardCheckin" type="button">)[^<]*',today)
    edit(r'^ *\$\{rewardReportActions\}\n','',flags=re.M)
    edit(r'^    const (?:rewardCredits|rewardHint|rewardDailyClaim|rewardPointsClaim) = document\.getElementById\("[^"]+"\);\n','',count=4,flags=re.M)
    cut('    function formatRewardExpiry(', '    function beginRewardAction(')
    edit(r'\[rewardCheckin, rewardDailyClaim, rewardPointsClaim\]', '[rewardCheckin]')
    edit(r'^      (?:if \(rewardCredits\)|const (?:points|cost|progressLabel|progressBar) =).*?\n','',count=5,flags=re.M)
    cut('      if (progressLabel)', '      if (!rewardActionActive')
    cut('        if (rewardDailyClaim)', '    async function refreshRewards()')
    edit(r'(?=^    async function refreshRewards\(\))','      }\n    }\n\n',flags=re.M)
    edit(r'(?<=rewardCheckin\.textContent = data && data\.checked_in_today \? )[^;]+;', quoted(done)+' : '+quoted(today)+';')
    edit(r'^        setRewardStatus\(data.daily_available[^\n]+\n','        setRewardStatus("");\n',flags=re.M)
    cut('    async function claimReward(kind)', '    function refreshUi(')
    edit(r'^        const creditsBefore = [^\n]+\n','',flags=re.M)
    edit(r'^          const issuedCredit = [^\n]+\n          setRewardStatus\(issuedCredit[^\n]+\n','          setRewardStatus('+quoted(success)+', "ok");\n',flags=re.M)
    edit(r'^    if \(reward(?:Daily|Points)Claim\) reward(?:Daily|Points)Claim.addEventListener\([^\n]+\n','',count=2,flags=re.M)
    edit(r'(?<=openAccount\.textContent = session \? )"[^"]*"',quoted(account))
    edit(r'^    document.addEventListener\("portal-reward-change", refresh\);\n','',flags=re.M)
    goal, checked = _GOALS[locale]
    edit(r'(?<=id="accountRewardGoal">)[^<]*', goal)
    edit(r'(?<=if \(goal\) goal.textContent = data && data.checked_in_today \? )[^;]+;', quoted(checked)+' : '+quoted(goal)+';')
    if any(term in source for term in old):
        raise ValueError('Legacy redemption controls remain in localized app')
    return source.encode()
