// This is the permanent v1 identity catalogue. Existing names, order and artwork
// must remain stable because reports store the slot, not a copy of the profile.
export const REPORT_CONTRIBUTOR_COUNT = 100_000;

const CHINESE_FAMILY = [...`
王李张刘陈杨黄赵吴周 徐孙马朱胡郭何高林罗
郑梁谢宋唐许韩冯邓曹 彭曾肖田董潘袁蔡蒋余
于杜叶程魏苏吕丁任沈 姚卢姜崔钟谭陆汪范金
石廖贾夏韦傅方白邹孟 熊秦邱江尹薛闫段雷侯
龙史陶黎贺顾毛郝龚邵 万钱严赖覃洪武莫孔汤
向常温康施文牛樊葛邢 安齐易乔伍庄聂章鲁岳
翟殷詹申欧耿关兰焦俞 左柳甘祝包宁尚符舒阮
纪梅童凌毕单季成苗谷 盛曲涂阳游翁邬蒙卓冷
佟应吉祁官仇晏连褚楼 计时席蓝危倪费池路昌
蒲景饶牟茅庞屠封满桑 鲍杭柴霍艾容乐戴闵奚
`.replace(/\s/gu, "")];

const CHINESE_GIVEN = `
思远 子涵 晨曦 文静 嘉宁 明轩 书瑶 宇航 佳音 若溪
思敏 子恒 晨阳 文杰 嘉怡 明哲 书涵 宇宁 佳欣 若琳
思源 子安 晨星 文轩 嘉成 明慧 书言 宇泽 佳琪 若宁
思齐 子昂 晨露 文昊 嘉辰 明远 书文 宇辰 佳怡 若瑜
思颖 子瑜 晨旭 文博 嘉悦 明睿 书航 宇昕 佳慧 若彤
思佳 子墨 晨辉 文清 嘉琪 明朗 书晴 宇晨 佳颖 若楠
思睿 子晴 晨依 文慧 嘉文 明泽 书恒 宇扬 佳莹 若云
思雨 子健 晨宁 文君 嘉敏 明俊 书雅 宇诚 佳昕 若晴
思琦 子谦 晨涛 文舒 嘉言 明达 书源 宇超 佳晨 若萱
思航 子君 晨昊 文韬 嘉轩 明磊 书逸 宇新 佳诺 若兰
欣然 俊杰 婉清 浩然 雨桐 安琪 清扬 博文 晓雯 逸凡
欣怡 俊逸 婉宁 浩宇 雨欣 安然 清和 博远 晓楠 逸晨
欣桐 俊彦 婉莹 浩轩 雨晴 安宁 清妍 博涵 晓琳 逸飞
欣雅 俊豪 婉仪 浩文 雨菲 安澜 清越 博雅 晓彤 逸宁
欣悦 俊成 婉婷 浩辰 雨萌 安怡 清雅 博宇 晓涵 逸轩
欣妍 俊哲 婉茹 浩洋 雨涵 安迪 清宁 博然 晓晨 逸然
欣宇 俊宇 婉晴 浩鸣 雨馨 安平 清韵 博洋 晓薇 逸阳
欣宜 俊伟 婉如 浩铭 雨洁 安南 清远 博韬 晓晴 逸辰
欣芸 俊凯 婉言 浩远 雨薇 安之 清悦 博达 晓敏 逸文
欣竹 俊毅 婉秋 浩峰 雨珊 安雅 清源 博超 晓兰 逸群
云帆 凯文 雅琴 亦辰 海宁 颖欣 维新 秋月 泽林 星宇
云舒 凯旋 雅雯 亦凡 海波 颖慧 维扬 秋雨 泽宇 星河
云青 凯元 雅慧 亦然 海燕 颖佳 维宁 秋颖 泽洋 星然
云翔 凯宁 雅静 亦航 海洋 颖君 维安 秋实 泽凯 星悦
云澜 凯迪 雅欣 亦安 海涛 颖文 维明 秋华 泽远 星晨
云峰 凯泽 雅楠 亦宁 海清 颖心 维嘉 秋阳 泽轩 星辰
云杉 凯铭 雅婷 亦晴 海川 颖然 维文 秋宁 泽文 星怡
云溪 凯诚 雅诗 亦涵 海峰 颖秋 维清 秋晨 泽宁 星瑜
云岚 凯博 雅晴 亦舒 海平 颖兰 维思 秋云 泽民 星朗
云舟 凯乐 雅洁 亦可 海英 颖之 维远 秋琳 泽涛 星语
`.trim().split(/\s+/u);

const ENGLISH_GIVEN = `
Adam Adrian Aidan Alan Albert Alexander Alice Alison Amelia Amy
Andrea Andrew Angela Anna Anthony April Arthur Audrey Ava Avery
Beatrice Benjamin Bethany Blake Brian Bridget Brooke Caleb Calvin Cameron
Candace Cara Carl Caroline Casey Catherine Cecilia Charles Charlotte Chloe
Claire Clara Colin Connor Curtis Daisy Dana Daniel Daphne David
Dean Deborah Declan Derek Diana Dominic Dorothy Dylan Eden Edward
Eleanor Elena Eli Elias Elijah Eliza Elizabeth Ella Ellen Elliot
Emily Emma Eric Erin Ethan Eva Evan Evelyn Faith Felix
Fiona Florence Frances Francis Gabriel Georgia Grace Graham Gregory Hannah
Harriet Hazel Heather Helena Henry Holly Hugo Ian Ingrid Irene
Iris Isaac Isabel Ivy Jack Jacob James Jane Jasper Jean
Jenna Jennifer Jeremy Jesse Jessica Joanna Joel John Jonah Jordan
Joseph Josephine Joshua Julia Julian Julie Justin Kara Katherine Kayla
Keith Kevin Lara Laura Lauren Leah Leonard Leo Lewis Liam
Lillian Lily Logan Louis Louise Lucas Lucy Luke Lydia Marcus
Margaret Maria Marina Mark Martha Martin Mary Mason Matilda Matthew
Maya Megan Melanie Mia Michael Miles Molly Morgan Naomi Natalie
Nathan Neil Nicholas Noah Nora Oliver Olivia Owen Paige Patrick
Paul Peter Phoebe Rachel Rebecca Richard Robert Rose Rowan Ruby
Ruth Ryan Samuel Sarah Sean Simon Sophie Stella Thomas Zoe
`.trim().split(/\s+/u);

const ENGLISH_FAMILY = `
Abbott Adams Allen Anderson Andrews Archer Armstrong Arnold Atkinson Austin
Bailey Baker Baldwin Barker Barnes Barrett Barton Bates Baxter Beck
Bell Bennett Benson Berry Bishop Black Blake Bolton Booth Bowman
Boyd Bradley Brady Brennan Briggs Brooks Brown Bryant Burke Burns
Burton Butler Caldwell Cameron Campbell Carey Carlson Carpenter Carr Carroll
Carter Chapman Chase Clarke Clayton Cole Coleman Collins Cook Cooper
Cox Craig Crawford Cross Curtis Dalton Daniels Davidson Davies Dawson
Dean Dixon Douglas Doyle Drake Duncan Dunn Edwards Elliott Ellis
Emerson Evans Everett Farrell Faulkner Ferguson Fernandez Fields Fisher Fleming
Fletcher Flynn Ford Foster Fowler Fox Francis Franklin Fraser Freeman
Gardner Garrett Gibson Gilbert Gill Gordon Graham Grant Gray Green
Griffin Griffiths Hall Hamilton Hammond Hampton Hansen Hardy Harper Harris
Harrison Hart Harvey Hawkins Hayes Henderson Henry Herbert Hicks Higgins
Hill Hoffman Holland Holmes Holt Hopkins Howard Hudson Hughes Hunt
Hunter Ingram Jackson Jacobs James Jenkins Jennings Jensen Johnson Johnston
Jones Jordan Kelly Kennedy Kent Kerr King Knight Lane Larson
Lawrence Lawson Lee Lewis Lindsay Little Lloyd Long Lowe Lynch
Mackenzie Manning Marsh Martin Mason Maxwell Meyer Miller Mills Mitchell
Monroe Moore Morgan Morris Murphy Murray Nelson Newman Newton Nichols
Nolan Palmer Parker Perry Peters Peterson Phillips Pierce Porter Powell
`.trim().split(/\s+/u);

const CHINESE_PROFILES = CHINESE_FAMILY.length * CHINESE_GIVEN.length;
const AVATAR_PALETTES = [
  ["#e1f2ee", "#286859"], ["#e6eefb", "#345992"], ["#eee9fa", "#674796"],
  ["#ffecdf", "#994c27"], ["#f7e5ea", "#91445e"], ["#e9f1de", "#506e32"],
  ["#e1f0f2", "#336973"], ["#f5eedc", "#806126"],
];

function gridAvatar(index) {
  // Odd multiplication is a permutation modulo 2^17. Seventeen independent
  // mirrored cell pairs carry every bit. One fixed pair keeps all icons visible.
  const bits = ((index * 76159 + 29641) % 131072) + 131072;
  const [background, ink] = AVATAR_PALETTES[index % AVATAR_PALETTES.length];
  let path = "";
  for (let cell = 0; cell < 18; cell++) {
    if ((bits & (1 << cell)) === 0) continue;
    const x = 1 + cell % 3, y = 1 + Math.floor(cell / 3);
    path += `M${x} ${y}h1v1h-1zM${7 - x} ${y}h1v1h-1z`;
  }
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"><rect width="8" height="8" rx="1.5" fill="${background}"/><path fill="${ink}" d="${path}"/></svg>`;
  return `data:image/svg+xml,${encodeURIComponent(svg)}`;
}

export function reportContributorProfile(slot) {
  if (!Number.isInteger(slot) || slot < 1 || slot > REPORT_CONTRIBUTOR_COUNT) {
    throw new RangeError("invalid_contributor_slot");
  }
  const index = slot - 1;
  // Coprime to 100,000, so nearby slots vary while each full name occurs once.
  const nameIndex = (index * 35171 + 73819) % REPORT_CONTRIBUTOR_COUNT;
  let name;
  if (nameIndex < CHINESE_PROFILES) {
    name = CHINESE_FAMILY[Math.floor(nameIndex / CHINESE_GIVEN.length)]
      + CHINESE_GIVEN[nameIndex % CHINESE_GIVEN.length];
  } else {
    const offset = nameIndex - CHINESE_PROFILES;
    const given = ENGLISH_GIVEN[offset % ENGLISH_GIVEN.length];
    const family = ENGLISH_FAMILY[Math.floor(offset / ENGLISH_GIVEN.length)];
    name = `${given} ${family}`;
  }
  return { id: `kc-c-${String(slot).padStart(6, "0")}`, name, avatar: gridAvatar(index) };
}
