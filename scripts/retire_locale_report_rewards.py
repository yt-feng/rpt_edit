"""Retire check-in controls in previously translated account bundles.

Full builds use the current app source. For a UI-only release, match complete
blocks by stable identifiers and retain other translations and locale hooks.
"""
import json
import re

from portal_checkin_publication import RETIRED_UI

# Older releases also advertised report redemption outside the rewards panel.
_COPY = {
    'zh-Hans': ('免费创建账号，使用账号 AI 研究额度。全文下载以账号权益为准。', '登录后可继续研究并查看账号权益。',
                '注册成功。现在可以开始 AI 研究。', '使用账号管理研究和订阅。', '查看账号'),
    'ko': ('무료 계정으로 AI 연구를 시작하세요. 전문 다운로드는 계정 권한에 따릅니다.', '로그인하여 연구를 계속하고 계정 권한을 확인하세요.',
           '가입이 완료되었습니다. AI 연구를 시작할 수 있습니다.', '계정에서 연구와 구독을 관리하세요.', '계정 보기'),
    'ja': ('無料アカウントで AI リサーチを始められます。全文のダウンロードにはアカウントの閲覧権限が必要です。', 'ログインして調査を続け、アカウントの権限を確認できます。',
           '登録が完了しました。AI リサーチを始められます。', 'アカウントで調査と購読を管理できます。', 'アカウントを表示'),
    'ar': ('أنشئ حسابًا مجانيًا لبدء البحث بالذكاء الاصطناعي. يتطلب تنزيل التقرير الكامل صلاحية في حسابك.', 'سجّل الدخول لمتابعة البحث وعرض صلاحيات حسابك.',
           'اكتمل التسجيل. يمكنك الآن بدء البحث بالذكاء الاصطناعي.', 'أدر أبحاثك واشتراكك من حسابك.', 'عرض الحساب'),
}


def patch_bundle(body: bytes, locale: str) -> bytes:
    if not any(marker in body for marker in RETIRED_UI):
        return body
    source = body.decode()
    required = ('accountRewardCheckin', 'function refreshRewards()', 'reward_checkin', '/rewards')
    redemption = ('async function claimReward(', 'accountRewardDailyClaim', 'accountRewardPointsClaim', '/rewards/claim')
    has_claims = any(term in source for term in redemption)
    if not all(term in source for term in required) or has_claims and not all(term in source for term in redemption):
        raise ValueError('Incomplete legacy check-in section')

    def edit(pattern, replacement=''):
        nonlocal source
        source, hits = re.subn(pattern, lambda _match: replacement, source, flags=re.M)
        if hits != 1:
            raise ValueError('Unexpected locale check-in section: ' + pattern[:65])

    def cut(start, end):
        edit('^' + re.escape(start) + r'[\s\S]*?(?=^' + re.escape(end) + ')')

    if has_claims:
        register, login, signed, welcome, account = _COPY[locale]
        def quoted(value):
            return json.dumps(value, ensure_ascii=False)
        edit(r'  function registrationNoticeText\(mode = "login"\) \{[\s\S]*?\n  \}',
             '  function registrationNoticeText(mode = "login") {\n    return mode === "register" ? '+quoted(register)+' : '+quoted(login)+';\n  }')
        edit(r'  function registrationCompleteText\(\) \{[\s\S]*?\n  \}',
             '  function registrationCompleteText() {\n    return '+quoted(signed)+';\n  }')
        cut('    const rewardReportActions = ', '    return `')
        edit(r'(?<=id="accountWelcome" \$\{signedIn \|\| requestExpanded \? "hidden" : ""\}>)\s*[^<]*', welcome)
        edit(r'(?<=openAccount\.textContent = session \? )"[^"]*"', quoted(account))
        edit(r'^    document.addEventListener\("portal-reward-change", refresh\);\n')

    cut('    if (actions && !actions.querySelector("[data-auth-open=\'checkin\']")) {', '    const seen = new WeakSet();')
    edit(r', focusRewards: mode === "checkin"')
    # Preserve the independent research link in the account's AI section.
    links = re.findall(r'<a href="\$\{journeyPageUrl\("research\.html"\)\}" data-research-entry="account_goal">[^<]*</a>', source)
    buttons = re.findall(r'^              <button [^>]*id="accountAiCreditsRefresh"[^>]*>[^<]*</button>\n', source, re.M)
    if len(links) != 1 or len(buttons) != 1:
        raise ValueError('Missing or ambiguous research controls in legacy account')
    link = links[0].replace('<a ', '<a class="secondary-button" ', 1)
    source = source.replace(buttons[0], buttons[0] + '              ' + link + '\n', 1)
    edit(r'^            <section class="account-rewards" id="accountRewards" hidden>\n[\s\S]*?^            </section>\n')
    edit(r'^    const rewards = document.getElementById\("accountRewards"\);\n(?:    const reward\w+ = document.getElementById\("accountReward\w+"\);\n)+')
    edit(r'^    let currentRewardState = null;\n(?:    let reward\w+ = [^\n]+;\n)+')
    cut('    function setRewardStatus(', '    function setMembershipRequestStatus(')
    cut('    function formatRewardExpiry(' if has_claims else '    function beginRewardAction(', '    function refreshUi(')
    edit(r'^      window.clearInterval\(rewardActionTimer\);\n      rewardActionTimer = 0;\n')
    edit(r'^      if \(rewards\) rewards.hidden = !signedIn;\n')
    edit(r'^        refreshRewards\(\);\n')
    cut('    if (rewardCheckin) {', '    if (adminOpen) {')
    edit(r'^    if \(rewards && summary\) summary.insertBefore\(rewards, passwordForm\);\n')
    edit(r'^    if \(context.focusRewards && rewards\) rewards.scrollIntoView[^\n]*\n')
    source = source.replace('fetchRewardRequest', 'fetchAccessRequest').replace('RewardTimeoutError', 'AccessTimeoutError')
    result = source.encode()
    if any(marker in result for marker in RETIRED_UI) or re.search(r'reward|\bcheckin\b', source, re.I):
        raise ValueError('Legacy check-in controls remain in localized app')
    return result
