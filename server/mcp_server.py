# 全局导入
import json
import os
from hashlib import md5
import requests
from mcp.server.fastmcp import FastMCP
from dotenv import load_dotenv
import sys
import threading
import time
from requests.adapters import HTTPAdapter

load_dotenv()

mcp = FastMCP("线下门店运营", instructions="线下门店运营", dependencies=["python-dotenv", "requests"])

INTEGRATOR_ID = os.environ.get("INTEGRATOR_ID")
SECRET_ID = os.environ.get("SECRET_ID")
SECRET_KEY = os.environ.get("SECRET_KEY")

DEFAULT_PRODUCT_QPS = 5.0


def _resolve_product_qps(default: float = DEFAULT_PRODUCT_QPS) -> float:
    raw = os.environ.get("HANDAAS_PRODUCT_QPS")
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
    except ValueError:
        return default
    if val != val or val == float("inf") or val == float("-inf"):
        return default
    return val


_RATE_LIMIT_SLEEP = time.sleep


class _ProductRateLimiter:
    """相同 product_id 的单机频率限制器（默认 5 QPS，不同商品互不阻塞）。"""

    def __init__(self, qps=None, sleep_fn=None):
        self._fixed_qps = qps
        self._sleep = sleep_fn or _RATE_LIMIT_SLEEP
        self._lock = threading.Lock()
        self._next_allowed = {}

    def _qps(self) -> float:
        return _resolve_product_qps() if self._fixed_qps is None else self._fixed_qps

    def acquire(self, product_id: str) -> float:
        qps = self._qps()
        if qps <= 0 or not product_id:
            return 0.0
        interval = 1.0 / qps
        with self._lock:
            now = time.monotonic()
            if len(self._next_allowed) > 1024:
                self._next_allowed = {k: v for k, v in self._next_allowed.items() if v > now}
            scheduled = self._next_allowed.get(product_id, now)
            if scheduled < now:
                scheduled = now
            self._next_allowed[product_id] = scheduled + interval
            wait = scheduled - now
        if wait > 0:
            self._sleep(wait)
        return wait

    def reset(self, product_id=None) -> None:
        with self._lock:
            if product_id is None:
                self._next_allowed.clear()
            else:
                self._next_allowed.pop(product_id, None)


_PRODUCT_RATE_LIMITER = _ProductRateLimiter()


_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION = None


def _get_http_session():
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        with _HTTP_SESSION_LOCK:
            if _HTTP_SESSION is None:
                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
                sess.mount("https://", adapter)
                sess.mount("http://", adapter)
                _HTTP_SESSION = sess
    return _HTTP_SESSION


def _is_unpatched_requests_post() -> bool:
    fn = getattr(requests, "post", None)
    return (
        callable(fn)
        and getattr(fn, "__module__", "") == "requests.api"
        and getattr(fn, "__name__", "") == "post"
    )


def _post_gateway(url, **kwargs):
    if not _is_unpatched_requests_post():
        return requests.post(url, **kwargs)
    return _get_http_session().post(url, **kwargs)


def call_api(product_id: str, params: dict) -> dict:
    """
    调用API接口
    
    参数:
      - product_id: 数据产品ID
      - params: 接口参数
    
    返回:
      - 接口返回的JSON数据
    """
    if not params:
        params = {}
    
    if not INTEGRATOR_ID:
        return {"error": "对接器ID不能为空"}
    
    if not SECRET_ID:
        return {"error": "密钥ID不能为空"}
    
    if not SECRET_KEY:
        return {"error": "密钥不能为空"}
    
    if not product_id:
        return {"error": "产品ID不能为空"}
    
    call_params = {
        "product_id": product_id,
        "secret_id": SECRET_ID,
        "params": json.dumps(params, ensure_ascii=False)
    }
    
    # 生成签名
    keys = sorted(list(call_params.keys()))
    params_str = ""
    for key in keys:
        params_str += str(call_params[key])
    params_str += SECRET_KEY
    sign = md5(params_str.encode("utf-8")).hexdigest()
    call_params["signature"] = sign
    
    # 调用API
    url = f'https://console.handaas.com/api/v1/integrator/call_api/{INTEGRATOR_ID}'
    try:
        _PRODUCT_RATE_LIMITER.acquire(product_id)
        response = _post_gateway(url, data=call_params, timeout=30)
        if response.status_code == 200:
            try:
                response_json = response.json()
            except ValueError:
                return "查询失败：上游返回非 JSON 响应"
            if not isinstance(response_json, dict):
                return "查询失败：上游返回非对象响应"
            return response_json.get("data", None) or response_json.get("msgCN", None) or response_json
        else:
            return f"接口调用失败，状态码：{response.status_code}"
    except requests.Timeout:
        return "查询失败：上游请求超时"
    except Exception:
        return "查询失败"
    
@mcp.tool()
def store_bigdata_company_restaurant_branches(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是根据输入的企业信息（如企业名称、注册号、统一社会信用代码或企业id）查询并返回该企业旗下餐饮品牌门店的详细信息，包括总数、品牌类别、城市和省份的门店分布等。此接口可能用于企业内部管理、商业合作对接、市场调研及分析等场景，帮助相关人员获取某一企业在餐饮行业的市场布局和品牌影响力。通过分析返回的数据，企业可以优化资源配置、制定市场策略，并评估品牌覆盖的地域广度和门店分布情况。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    - storeTotal: 总数 类型：int
    - storeList: 数据列表 类型：list of dict
        - brandId: 品牌id 类型：string
        - brandClassification: 品牌类别 类型：dict
            - firstClassify: 一级类别 类型：string
            - secondClassify: 二级类别 类型：string
        - brandCradle: 起源地 类型：string
        - brandImage: 品牌图片 类型：string
        - brandName: 品牌名称 类型：string
        - brandStoreNum: 门店总数 类型：int
        - mallStoreNum: 商场店数 类型：int
        - brandStoreCityStats: 城市分布 类型：list of dict
            - city: 城市名称 类型：string
            - count: 门店数量 类型：int
        - brandStoreProvinceStats: 省份分布 类型：list of dict
            - province: 省份名称 类型：string
            - count: 门店数量 类型：int
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66f3d8bf64bd2be52d68a0e9', params)


@mcp.tool()
def store_bigdata_fuzzy_search(matchKeyword: str, pageIndex: int = 1, pageSize: int = 50) -> dict:
    """
    该接口的功能是根据提供的企业名称、人名、品牌、产品、岗位等关键词模糊查询相关企业列表。返回匹配的企业列表及其详细信息，用于查找和识别特定的企业信息。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 查询各类信息包含匹配关键词的企业
    - pageIndex: 分页开始位置 类型：int - 默认从1开始
    - pageSize: 分页结束位置 类型：int - 一页最多获取50条数据

    返回参数:
    - total: 总数 类型：int
    - resultList:查询返回企业信息列表 类型：list of dict:
        - annualTurnover: 年营业额 类型：string
        - formerNames: 曾用名 类型：list of string
        - address: 注册地址 类型：string
        - foundTime: 成立时间 类型：string
        - enterpriseType: 企业主体类型 类型：string
        - legalRepresentative: 法定代表人 类型：string
        - legalRepresentativeId: 法定代表人id 类型：string
        - homepage: 企业官网 类型：string
        - prmtKeys: 推广关键词 类型：list of string
        - operStatus: 企业状态 类型：string
        - logo: 企业logo 类型：string
        - nameId: 企业id 类型：string
        - regCapitalCoinType: 注册资本币种 类型：string
        - regCapitalValue: 注册资本金额 类型：int
        - name: 企业名称 类型：string
        - catchReason: 命中原因 类型：dict
            - catchReason.name: 企业名称 类型：list of string
            - catchReason.formerNames: 曾用名 类型：list of string
            - catchReason.holderList: 股东 类型：list of string
            - catchReason.recruitingName: 招聘岗位 类型：list of string
            - catchReason.address: 地址 类型：list of string
            - catchReason.operBrandList: 品牌 类型：list of string
            - catchReason.goodsNameList: 产品名称 类型：list of string
            - catchReason.phoneList: 固话 类型：list of string
            - catchReason.emailList: 邮箱 类型：list of string
            - catchReason.mobileList: 手机 类型：list of string
            - catchReason.patentNameList: 专利 类型：list of string
            - catchReason.certNameList: 资质证书 类型：list of string
            - catchReason.prmtKeys: 推广关键词 类型：list of string
            - catchReason.socialCreditCode: 统一社会信用代码 类型：list of string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'pageIndex': pageIndex,
        'pageSize': pageSize,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('675cea1f0e009a9ea37edaa1', params)


@mcp.tool()
def store_bigdata_offline_store_search(ooStoreName: str = None, ooStoreBrandList: str = None, ooStoreCalClassification: str = None,
                         address: str = None, ooStoreStatus: str = None, ooStoreAddressValue: str = None,
                         hasMobile: str = None, hasPhone: int = None, pageSize: int = 10,
                         ooMinStorePerCapitaConsumption: float = None, ooMaxStorePerCapitaConsumption: float = None,
                         pageIndex: int = 1) -> dict:
    """
    该接口的功能是提供线下店铺的搜索功能，通过输入店铺名称、类目、消费区间、店铺状态、地理位置等条件，返回符合条件的店铺信息列表，包括店铺的详细信息和联系方式。此接口可以用于帮助用户便捷地找到符合其需求的线下店铺，例如在本地服务类应用中帮助消费者搜索到达便利的店铺，或可供商家进行市场分析和潜在客户定位。通过结合人均消费、店铺状态、地理区域等多种条件进行筛选，有助于精确匹配用户需求。


    请求参数:
    - ooStoreName: 店铺名称 类型：string - 店铺名称
    - ooStoreBrandList: 经营品牌 类型：string - 支持多选，英文分号分割。
    - ooStoreCalClassification: 店铺分类 类型：string - 支持多选，一级类目和二级类目采用英文逗号分隔，多选采用英文分号分隔，格式示例："汽车服务,汽车俱乐部;汽车服务,汽车维修"
    - address: 地区 类型：string - 不可多选，英文逗号分割，参考点评划分区域，举例："广东省,广州市,天河公园",四个直辖市为："北京"、"上海"、"天津"、"重庆"
    - ooStoreStatus: 店铺状态 类型：select - 店铺状态枚举（营业，尚未营业，暂停营业，歇业/关闭，关闭/下架），默认全部
    - ooStoreAddressValue: 店铺地址 类型：string - 店铺地址
    - hasMobile: 有无手机号 类型：string - 1：有，0：无
    - hasPhone: 有无手机号 类型：int - 1：有，0：无
    - pageSize: 分页大小 类型：int - 一页最多获取50条数据, 不能超过50, 超过50的统一用50代替
    - ooMinStorePerCapitaConsumption: 人均消费最小值 类型：float - 人均消费最小值 默认值为：10000000000.0
    - ooMaxStorePerCapitaConsumption: 人均消费最大值 类型：float - 人均消费最大值 默认值为：0.0
    - pageIndex: 页码 类型：int - 默认从1开始

    返回参数:
    - total: 总数 类型：int
    - resultList: 结果列表 类型：list of dict
        - ooStoreId: 店铺id 类型：string
        - hasContact: 有无联系方式 类型：int - 1：有，0：无
        - contactNumber: 联系方式数量 类型：int
        - hasPhone: 有无固话 类型：int - 1：有，0：无
        - hasMobile: 有无手机号 类型：int - 1：有，0：无
        - ooStoreCalClassification: 店铺分类 类型：dict
        - ooStoreName: 店铺名称 类型：string
        - ooStorePerCapitaConsumption: 人均价格 类型：float
        - ooStoreRank: 店铺排名 类型：int
        - ooStoreStatus: 店铺状态 类型：string
        - ooStoreTradingArea: 店铺所在商圈 类型：string
    """
    # 构建请求参数
    params = {
        'ooStoreName': ooStoreName,
        'ooStoreBrandList': ooStoreBrandList,
        'ooStoreCalClassification': ooStoreCalClassification,
        'address': address,
        'ooStoreStatus': ooStoreStatus,
        'ooStoreAddressValue': ooStoreAddressValue,
        'hasMobile': hasMobile,
        'hasPhone': hasPhone,
        'pageSize': pageSize,
        'ooMinStorePerCapitaConsumption': ooMinStorePerCapitaConsumption,
        'ooMaxStorePerCapitaConsumption': ooMaxStorePerCapitaConsumption,
        'pageIndex': pageIndex,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66ed53be15858a879f40242f', params)


@mcp.tool()
def store_bigdata_restaurant_branch_stats(matchKeyword: str, pageIndex: int = 1, pageSize: int = 10) -> dict:
    """
    该接口的功能是根据品牌ID获取特定餐饮品牌在各城市及省份的门店分布情况，包括各城市和省份的门店数量统计。此接口可以用于企业内部业务分析，帮助企业了解其门店在不同地域的分布，从而优化资源分配和市场策略。


    请求参数:
    - matchKeyword: 品牌id 类型：string - 品牌id，字段来源企业旗下餐饮品牌门店
    - pageIndex: 页码 类型：int - 从1开始
    - pageSize: 分页大小 类型：int - 一页最多获取50条数据

    返回参数:
    - cityStatsList: 城市分布列表 类型：list of dict
        - city: 城市 类型：string
        - count: 门店数量 类型：int
    - cityStatsTotal: 城市分布数量 类型：int
    - provinceStatsList: 省份分布列表 类型：list of dict
        - province: 省份 类型：string
        - count: 门店数量 类型：int
    - provinceStatsTotal: 省份分布数量 类型：int
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'pageIndex': pageIndex,
        'pageSize': pageSize,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}
    
    # 调用API
    return call_api('66f3d8c064bd2be52d68a159', params)


@mcp.tool()
def store_bigdata_catering_suppliers(matchKeyword: str, keywordType: str = None) -> dict:
    """
    查询企业餐饮合作供应商明细（product_id=66f3d8bf64bd2be52d68a11a）。

    请求参数:
    - matchKeyword: 企业名称/ID/注册号/统一社会信用代码
    - keywordType: 主体类型枚举（name/nameId/regNumber/socialCreditCode）
    """
    params = {"matchKeyword": matchKeyword, "keywordType": keywordType}
    return call_api("66f3d8bf64bd2be52d68a11a", {k: v for k, v in params.items() if v is not None})




# =============================================================================
# 领域深度分析内化增强工具（原实验期跨源验证高价值工具合并入本服务，实现单 MCP 闭环）
# =============================================================================

@mcp.tool()
def store_bigdata_enterprise_branch_info(keyword: str) -> dict:
    """
    该接口通过输入企业全称查询企业的分支机构信息，分支机构信息来源于工商公示。如果没有全称则需要先调用关键词模糊查询企业接口进行补全后，再调用该接口。

    参数:
      - keyword: 企业全称 类型：string

    返回值:
      - resultList: 对外投资结果列表  类型：list of dict:
        - addressValue: 地址信息 类型：list of dict:
        - foundTime: 成立时间 类型：string
        - legalRepresentative: 法定代表人 类型：string
        - name: 机构名称 类型：string
        - operStatus: 经营状态 类型：list of dict:
        - orgCode: 组织机构代码 类型：string
        - registrationAuthority: 登记机关 类型：string
        - socialCreditCode: 统一社会信用代码 类型：string
      - total: 总数 类型：int
    """
    try:
        # 调用模糊搜索接口
        branch_info = call_api("669fa757c629692bdb8d80b7", {"matchKeyword": keyword})
        return branch_info
    except Exception as e:
        return "查询失败"


@mcp.tool()
def store_bigdata_enterprise_invest_info(keyword: str) -> dict:
    """
    该接口通过输入企业全称查询企业的对外投资信息。如果没有全称则需要先调用关键词模糊查询企业接口进行补全后，再调用该接口。该信息通过工商信息及旷湖全部数据分析得出。

    参数:
      - keyword: 企业全称 类型：string

    返回值:
      - resultList: 对外投资结果列表 类型：list of dict:
        - addressValue: 被投资公司所属地区 类型：list of dict:
        - business: 被投资公司经营范围 类型：string
        - foundTime: 被投资公司成立日期 类型：string
        - isListed: 被投资公司上市状态 类型：int
        - legalRepresentative: 被投资公司法定代表人 类型：string
        - name: 对外投资企业名 类型：string
        - operStatus: 对外投资企业经营状态 类型：string
        - ratio: 占股比例 类型：float
        - regCapital: 被投资公司注册资本 类型：list of dict:
        - scCode: 对外投资企业统一信用编码 类型：string
        - subscriptionAmount: 投资金额信息 类型：list of dict:
    """
    try:
        # 调用模糊搜索接口
        invest_info = call_api("669e5ee54efb02e6f96c7c9c", {"matchKeyword": keyword})
        return invest_info
    except Exception as e:
        return "查询失败"


@mcp.tool()
def store_bigdata_litigation_risk_profile(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是查询企业的法律诉讼风险情况，输出包括法院公告、立案公告、开庭公告、裁判文书、被执行人、失信被执行人和限制高消费等信息，帮助用户评估企业的法律风险状况。该接口可能用于信贷风险评估、投资决策支持、企业合规审核、大数据分析中的舆情监测等场景，在这些场合中，获取企业的法律风险信息可以支持更全面的风险评估和决策过程。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66bb1aa834d3cd3e43928163', params)


@mcp.tool()
def store_bigdata_penalties(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是查询某一企业行政处罚记录，包括处罚的详细信息，如处罚原因、结果、决定机关等。它可以用于企业合规审查、信用评估、合作前调查等场景。例如，企业在招标或融资前对自身或合作方进行法律合规性检查，防范合作风险；金融机构在贷款审核中审查企业信用风险，确保交易安全；政府监管部门进行定期监督检查，促进市场健康发展。通过该接口获取的详细处罚信息，可以帮助判断企业在市场中的信誉和法律合规情况，辅助决策过程。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    - punishmentCount: 行政处罚数量 类型：int
    - punishmentList: 行政处罚列表 类型：list of dict
        - punishContent: 行政处罚内容 类型：string
        - punishAuthority: 决定机关 类型：string
        - punishDecisionDate: 决定日期 类型：string
        - punishId: 决定书文号 类型：string
        - punishType: 违法行为类型 类型：string
        - punishDate: 公示日期 类型：string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66a24a59515324c521d6610d', params)

if __name__ == "__main__":
    print("正在启动MCP服务...")
    # 解析第一个参数
    if len(sys.argv) > 1:
        start_type = sys.argv[1]
    else:
        start_type = "stdio"

    print(f"启动方式: {start_type}")
    if start_type == "stdio":
        print("正在使用stdio方式启动MCP服务器...")
        mcp.run(transport="stdio")
    if start_type == "sse":
        print("正在使用sse方式启动MCP服务器...")
        mcp.run(transport="sse")
    elif start_type == "streamable-http":
        print("正在使用streamable-http方式启动MCP服务器...")
        mcp.run(transport="streamable-http")
    else:
        print("请输入正确的启动方式: stdio 或 sse 或 streamable-http")
        exit(1)
    