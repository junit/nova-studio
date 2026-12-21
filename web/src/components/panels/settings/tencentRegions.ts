export interface RegionDomainConfig {
  region: string
  name: string
  primary: string
  backup: string
}

export const OFFICIAL_REGIONS: RegionDomainConfig[] = [
  {
    region: 'china',
    name: '中国',
    primary: 'console.tim.qq.com',
    backup: 'adminapi.my-imcloud.com',
  },
  {
    region: 'singapore',
    name: '新加坡',
    primary: 'adminapisgp.im.qcloud.com',
    backup: 'adminapisgp.my-imcloud.com',
  },
  {
    region: 'seoul',
    name: '首尔',
    primary: 'adminapikr.im.qcloud.com',
    backup: 'adminapikr.my-imcloud.com',
  },
  {
    region: 'tokyo',
    name: '东京',
    primary: 'adminapijpn.im.qcloud.com',
    backup: 'adminapijpn.my-imcloud.com',
  },
  {
    region: 'frankfurt',
    name: '法兰克福',
    primary: 'adminapiger.im.qcloud.com',
    backup: 'adminapiger.my-imcloud.com',
  },
  {
    region: 'silicon_valley',
    name: '硅谷',
    primary: 'adminapiusa.im.qcloud.com',
    backup: 'adminapiusa.my-imcloud.com',
  },
  {
    region: 'jakarta',
    name: '雅加达',
    primary: 'adminapiidn.im.qcloud.com',
    backup: 'adminapiidn.my-imcloud.com',
  },
  {
    region: 'riyadh',
    name: '利雅得',
    primary: 'adminapiksa.im.qcloud.com',
    backup: 'adminapiksa.my-imcloud.com',
  },
]

export interface LiveRegionConfig {
  region: string
  name: string
  shortName: string
  endpoint: string
  isRecommended?: boolean
}

export const OFFICIAL_LIVE_REGIONS: LiveRegionConfig[] = [
  {
    region: 'ap-guangzhou',
    name: '就近地域接入（推荐，只支持非金融区）',
    shortName: '就近推荐',
    endpoint: 'live.tencentcloudapi.com',
    isRecommended: true,
  },
  {
    region: 'ap-guangzhou',
    name: '华南地区（广州）',
    shortName: '广州',
    endpoint: 'live.ap-guangzhou.tencentcloudapi.com',
  },
  {
    region: 'ap-shanghai',
    name: '华东地区（上海）',
    shortName: '上海',
    endpoint: 'live.ap-shanghai.tencentcloudapi.com',
  },
  {
    region: 'ap-nanjing',
    name: '华东地区（南京）',
    shortName: '南京',
    endpoint: 'live.ap-nanjing.tencentcloudapi.com',
  },
  {
    region: 'ap-beijing',
    name: '华北地区（北京）',
    shortName: '北京',
    endpoint: 'live.ap-beijing.tencentcloudapi.com',
  },
  {
    region: 'ap-chengdu',
    name: '西南地区（成都）',
    shortName: '成都',
    endpoint: 'live.ap-chengdu.tencentcloudapi.com',
  },
  {
    region: 'ap-chongqing',
    name: '西南地区（重庆）',
    shortName: '重庆',
    endpoint: 'live.ap-chongqing.tencentcloudapi.com',
  },
  {
    region: 'ap-hongkong',
    name: '港澳台地区（中国香港）',
    shortName: '中国香港',
    endpoint: 'live.ap-hongkong.tencentcloudapi.com',
  },
  {
    region: 'ap-singapore',
    name: '亚太东南（新加坡）',
    shortName: '新加坡',
    endpoint: 'live.ap-singapore.tencentcloudapi.com',
  },
  {
    region: 'ap-jakarta',
    name: '亚太东南（雅加达）',
    shortName: '雅加达',
    endpoint: 'live.ap-jakarta.tencentcloudapi.com',
  },
  {
    region: 'ap-bangkok',
    name: '亚太东南（曼谷）',
    shortName: '曼谷',
    endpoint: 'live.ap-bangkok.tencentcloudapi.com',
  },
  {
    region: 'ap-seoul',
    name: '亚太东北（首尔）',
    shortName: '首尔',
    endpoint: 'live.ap-seoul.tencentcloudapi.com',
  },
  {
    region: 'ap-tokyo',
    name: '亚太东北（东京）',
    shortName: '东京',
    endpoint: 'live.ap-tokyo.tencentcloudapi.com',
  },
  {
    region: 'na-ashburn',
    name: '美国东部（弗吉尼亚）',
    shortName: '弗吉尼亚',
    endpoint: 'live.na-ashburn.tencentcloudapi.com',
  },
  {
    region: 'na-siliconvalley',
    name: '美国西部（硅谷）',
    shortName: '硅谷',
    endpoint: 'live.na-siliconvalley.tencentcloudapi.com',
  },
  {
    region: 'sa-saopaulo',
    name: '南美地区（圣保罗）',
    shortName: '圣保罗',
    endpoint: 'live.sa-saopaulo.tencentcloudapi.com',
  },
  {
    region: 'eu-frankfurt',
    name: '欧洲地区（法兰克福）',
    shortName: '法兰克福',
    endpoint: 'live.eu-frankfurt.tencentcloudapi.com',
  },
]
