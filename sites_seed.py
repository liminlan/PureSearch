# -*- coding: utf-8 -*-
"""
sites_seed.py —— 本地站点库种子数据（喂给 ps_pool.init_sites_db 建 sites.db）

作用：当「网站」分类结果不足 5 条时，用它兜底，保证前端不空档。
全部是真实存在的站点主页，不编造域名；keywords 里放了中文别名和拼音，方便模糊命中。

用法：
    python sites_seed.py            # 生成/重置 sites.db
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ps_pool import init_sites_db, SITES_DB, search_sites

# name, url, desc, keywords
SITES = [
    # ---- 官方 / 政务 / 公共服务 ----
    ("中国知网", "https://www.cnki.net", "学术论文与文献检索平台", "cnki 知网 论文 文献 学术 期刊 中国"),
    ("中国政府网", "https://www.gov.cn", "国务院政策文件与政务公开", "gov 政府 国务院 政策 政务 中国"),
    ("国家法律法规数据库", "https://flk.npc.gov.cn", "现行法律法规条文查询", "法律 法规 条文 人大 中国"),
    ("中国裁判文书网", "https://wenshu.court.gov.cn", "法院判决书全文检索", "判决 法院 案例 司法 中国"),
    ("中国庭审公开网", "https://tingshen.court.gov.cn", "法院庭审直播与回放", "庭审 直播 法院 中国"),
    ("国家统计局", "https://www.stats.gov.cn", "统计年鉴与国民经济数据", "统计 数据 年鉴 gdp 中国"),
    ("中国政府采购网", "https://www.ccgp.gov.cn", "政府采购与招标公告", "招标 采购 政采 中国"),
    ("中国民航局", "https://www.caac.gov.cn", "民航政策与航班管理", "民航 航班 航空 中国"),
    ("中国铁路", "https://www.china-railway.com.cn", "铁路总公司官网", "铁路 铁总 高铁 中国"),
    ("中国铁路12306", "https://www.12306.cn", "火车票查询与购票", "12306 火车票 高铁 购票 抢票 中国"),
    ("中国天气网", "https://www.weather.com.cn", "天气预报与气象服务", "天气 预报 气温 气象 中国"),
    ("中国国家图书馆", "https://www.nlc.cn", "馆藏检索与数字资源", "图书馆 国图 借书 文献 中国"),
    ("中国科普博览", "https://www.kepu.net.cn", "中科院科普内容平台", "科普 科学 中科院 中国"),

    # ---- 教育 / 考试 ----
    ("中国大学MOOC", "https://www.icourse163.org", "高校在线课程平台", "mooc 慕课 网课 课程 大学 中国"),
    ("学信网", "https://www.chsi.com.cn", "学历学籍与成绩查询", "学历 学籍 成绩 毕业 中国"),
    ("中国研究生招生信息网", "https://yz.chsi.com.cn", "考研报名与调剂信息", "考研 研究生 招生 调剂 中国"),
    ("中国教育考试网", "https://www.neea.edu.cn", "四六级/教资/普通话报名", "考试 四六级 教资 普通话 报名 中国"),

    # ---- 新闻资讯 ----
    ("央视网", "https://www.cctv.com", "央视新闻与节目视频", "央视 cctv 新闻 视频 中国"),
    ("人民网", "https://www.people.com.cn", "人民日报旗下新闻门户", "人民日报 新闻 时政 中国"),
    ("新华网", "https://www.news.cn", "新华社新闻门户", "新华社 新闻 时政 中国"),
    ("中国新闻网", "https://www.chinanews.com.cn", "中新社新闻与专题", "中新社 新闻 中国"),
    ("中国网", "https://www.china.com.cn", "国家重点新闻网站", "新闻 对外传播 中国"),
    ("中国日报中文网", "https://cn.chinadaily.com.cn", "中国日报中文版", "中国日报 英语 新闻 中国"),
    ("环球网", "https://www.huanqiu.com", "国际新闻与时事评论", "国际 新闻 时事 中国"),
    ("中青在线", "https://www.cyol.com", "中国青年报官方网站", "青年报 青年 新闻 中国"),

    # ---- 金融 / 运营商 / 能源 ----
    ("中国银行", "https://www.boc.cn", "银行卡与个人金融服务", "银行 金融 存款 中国"),
    ("中国邮政储蓄银行", "https://www.psbc.com", "储蓄卡与贷款服务", "邮政储蓄 银行 中国"),
    ("中国移动", "https://www.10086.cn", "手机套餐与话费查询", "移动 话费 套餐 5g 中国"),
    ("中国联通", "https://www.10010.com", "手机套餐与宽带办理", "联通 宽带 套餐 中国"),
    ("中国电信", "https://www.189.cn", "宽带与套餐办理", "电信 宽带 套餐 中国"),
    ("国家电网", "https://www.sgcc.com.cn", "电费缴纳与供电服务", "电网 电费 供电 中国"),
    ("中国石化", "https://www.sinopec.com", "加油站与油品服务", "石化 加油 油品 中国"),
    ("中国石油", "https://www.cnpc.com.cn", "加油站与油气业务", "石油 加油 油品 中国"),
    ("中国邮政", "https://www.chinapost.com.cn", "邮政寄递与EMS", "邮政 快递 ems 寄件 中国"),

    # ---- 生活服务 ----
    ("顺丰速运", "https://www.sf-express.com", "快递下单与物流查询", "顺丰 快递 物流 寄件"),
    ("高德地图", "https://www.amap.com", "地图导航与路况", "地图 导航 路线 高德"),
    ("百度地图", "https://map.baidu.com", "地图导航与公交查询", "地图 导航 公交 百度"),
    ("携程旅行", "https://www.ctrip.com", "机票酒店与跟团游", "携程 机票 酒店 旅游 攻略"),
    ("去哪儿", "https://www.qunar.com", "机票比价与酒店预订", "去哪儿 机票 酒店 比价"),
    ("飞猪", "https://www.fliggy.com", "阿里旗下旅行预订", "飞猪 旅行 酒店 门票"),
    ("马蜂窝", "https://www.mafengwo.cn", "旅游攻略与游记", "攻略 旅游 游记 自由行"),
    ("大众点评", "https://www.dianping.com", "餐饮商户评价与探店", "点评 餐饮 探店 评分"),
    ("美团", "https://www.meituan.com", "外卖团购与到店服务", "美团 外卖 团购"),
    ("饿了么", "https://www.ele.me", "外卖点餐平台", "饿了么 外卖 点餐"),

    # ---- 电商 ----
    ("京东", "https://www.jd.com", "自营电商与物流", "京东 购物 电商 自营"),
    ("淘宝", "https://www.taobao.com", "综合电商平台", "淘宝 购物 电商"),
    ("天猫", "https://www.tmall.com", "品牌旗舰店电商", "天猫 购物 电商 旗舰店"),
    ("拼多多", "https://www.pinduoduo.com", "低价电商与百亿补贴", "拼多多 补贴 电商"),
    ("唯品会", "https://www.vip.com", "品牌特卖电商", "唯品会 特卖 电商"),
    ("苏宁易购", "https://www.suning.com", "家电3C电商", "苏宁 家电 电商"),
    ("闲鱼", "https://www.goofish.com", "二手闲置交易", "闲鱼 二手 闲置 交易"),
    ("转转", "https://www.zhuanzhuan.com", "二手数码交易", "转转 二手 数码"),

    # ---- 内容 / 社区 / 影音 ----
    ("豆瓣", "https://www.douban.com", "影评书评与兴趣社区", "豆瓣 影评 书评 评分 电影 书籍"),
    ("知乎", "https://www.zhihu.com", "问答社区与知识分享", "知乎 问答 提问 知识"),
    ("哔哩哔哩", "https://www.bilibili.com", "弹幕视频与番剧", "b站 bilibili 视频 番剧 弹幕"),
    ("腾讯视频", "https://v.qq.com", "剧集综艺与电影", "腾讯视频 剧集 综艺 电影"),
    ("爱奇艺", "https://www.iqiyi.com", "长视频平台", "爱奇艺 剧集 综艺 电影"),
    ("优酷", "https://www.youku.com", "长视频平台", "优酷 剧集 综艺"),
    ("芒果TV", "https://www.mgtv.com", "综艺与剧集", "芒果 综艺 剧集"),
    ("网易云音乐", "https://music.163.com", "音乐播放与歌单", "网易云 音乐 歌单"),
    ("QQ音乐", "https://y.qq.com", "音乐播放与曲库", "qq音乐 音乐 歌曲"),

    # ---- 技术 / 开发 ----
    ("GitHub", "https://github.com", "全球最大代码托管与开源社区", "代码 开源 仓库 源码 github git"),
    ("Gitee 码云", "https://gitee.com", "国内代码托管平台", "码云 代码 托管 开源 gitee"),
    ("Stack Overflow", "https://stackoverflow.com", "英文技术问答社区", "stackoverflow 问答 编程 报错"),
    ("掘金", "https://juejin.cn", "前端后端技术社区", "掘金 技术 前端 后端 博客"),
    ("CSDN", "https://www.csdn.net", "中文技术博客与问答", "csdn 技术 博客 教程"),
    ("开源中国", "https://www.oschina.net", "开源项目与资讯", "开源中国 osc 开源 资讯"),
    ("菜鸟教程", "https://www.runoob.com", "编程入门教程", "菜鸟教程 教程 入门 语法"),
    ("Python 官网", "https://www.python.org", "Python 下载与官方文档", "python 下载 文档 官方"),
    ("PyPI", "https://pypi.org", "Python 包索引", "pypi python 包 依赖 库"),
    ("npm", "https://www.npmjs.com", "Node.js 包索引", "npm node 包 依赖 前端"),
    ("MDN Web Docs", "https://developer.mozilla.org", "Web 标准与前端文档", "mdn web 前端 文档 html css js"),
]


def build(path=None, reset=False):
    path = path or SITES_DB
    if reset and os.path.exists(path):
        os.remove(path)
    rows = [{"name": n, "url": u, "desc": d, "keywords": k, "category": "website",
             "weight": 10 if "中国" in n else 0} for n, u, d, k in SITES]
    conn = init_sites_db(path, rows)
    cnt = conn.execute("SELECT COUNT(*) FROM sites").fetchone()[0]
    conn.close()
    print("sites.db:", path, "| 条目:", cnt)
    return cnt


if __name__ == "__main__":
    build(reset="--reset" in sys.argv)
    for q in ("中国", "python", "电影", "快递"):
        got = search_sites(q, limit=5)
        print("\n查询 %-8s → %d 条" % (q, len(got)))
        for g in got:
            print("   ", g["title"], g["url"])
