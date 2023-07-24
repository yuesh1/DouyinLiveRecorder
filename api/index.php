<?php

/**
 * Author: Hmily
 * Github:https://github.com/ihmily
 * Date: 2023-07-20 21:06:20
 * Copyright (c) 2023 by Hmily, All Rights Reserved.
 * Function:Spider about the stream url of douyin live
 * Address:https://github.com/ihmily/DouyinLiveRecorder
 */

header('Content-type: application/json; charset=utf-8');

if(empty($_GET['url'])){
    exit(json_encode(['code'=>-2,'msg'=>'请输入抖音直播间地址'],448));
}
$live_url=$_GET['url'];
$pattern = "/^https:\/\/v\.douyin\.com\/\w+\/$/";
if (preg_match($pattern, $live_url)) {
    // 判断是否是app端分享链接，如果是则转为PC网页端地址，否则无法解析
    // 示例链接：
    // $live_url="https://live.douyin.com/187615265444";
    $json_str=get_curl("https://hmily.vip/api/dy/live/convert.php?url=".$live_url);
    $json_data=json_decode($json_str,true);
    $live_url = $json_data['long_url'];
}

$json_data2=get_json_data($live_url);
$return=get_stream_url2($json_data2,$live_url);  // 选用第二种方式
exit(json_encode($return,448));


function get_json_data($url) {
    $headers = array(
    'User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/115.0',
    'Accept-Language: zh-CN,zh;q=0.8,zh-TW;q=0.7,zh-HK;q=0.5,en-US;q=0.3,en;q=0.2',
    'Referer: https://live.douyin.com/',
    );
    
    $cookies='';
    
    $html_str = get_curl($url,$headers,$cookies);
    preg_match('/<script id="RENDER_DATA" type="application\/json">(.*?)<\/script><script type=/', $html_str, $matches);
    $quote_json_str = $matches[1];
    $unquote_json_str = urldecode($quote_json_str);
    $json_data = json_decode($unquote_json_str, true);
    return $json_data;
}


# 第一种数据
function get_stream_url($json_data) {
    $initialState = $json_data['app']['initialState'];
    $streamStore = $initialState['streamStore'];
    $roomStore = $initialState['roomStore'];
    $is_login = $json_data['app']['odin']['user_is_login'];
    $streamData = $streamStore['streamData']['H265_streamData']['options'];
    $stream = $streamStore['streamData']['H265_streamData']['stream'];
    $stream2 = $streamStore['streamData']['H264_streamData']['stream'];
    $anchor_name = $roomStore['roomInfo']['anchor']['nickname'];
    $data=array();
    if ($stream === null) {
        $data=["live_status"=>'主播未开播或者直播已经结束！'];
    } else {
        
        $m3u8_url = $stream['origin']['main']['hls'];
        $m3u8_url2 = $stream2['origin']['main']['hls'];
        $data=["title"=>$live_title,'stream'=>['m3u8_url_265'=>$m3u8_url,'m3u8_url_264'=>$m3u8_url2]];
    }
    $return=[
    'code'=>0,
    'status'=>'解析成功',
    'anchor_name'=>$anchor_name,
    'live_url'=>$live_url,
    'data'=>$data,
    'source'=>'源码地址：https://github.com/ihmily/DouyinLiveRecorder'
    ];
    return $return;
}


# 第二种数据（更好）
function get_stream_url2($json_data,$live_url) {
    $roomStore = $json_data['app']['initialState']['roomStore'];
    $roomInfo = $roomStore['roomInfo'];
    $anchor_name = $roomInfo['anchor']['nickname'];
    $live_title = $roomInfo['room']['title'] ;
    // 获取直播间状态
    $status = $roomInfo["room"]["status"]; // 直播状态2是正在直播.4是未开播
    $data=array();
    if ($status == 4) {
        $data=["live_status"=>'主播未开播或者直播已经结束！'];
    } else {
        $is_login = $json_data['app']['odin']['user_is_login'];
        $stream_url = $roomInfo['room']['stream_url'];
        // flv视频流链接
        $flv_url_list = $stream_url['flv_pull_url'];
        // m3u8视频流链接
        $m3u8_url_list = $stream_url['hls_pull_url_map'];
        $data=["title"=>$live_title,'stream'=>['flv_url_list'=>$flv_url_list,'m3u8_url_list'=>$m3u8_url_list]];

    }
    $return=[
    'code'=>0,
    'status'=>'解析成功',
    'anchor_name'=>$anchor_name,
    'live_url'=>$live_url,
    'data'=>$data,
    'source'=>'源码地址：https://github.com/ihmily/DouyinLiveRecorder'
    ];
    return $return;
}


// 封装的CURL函数
function get_curl($url,$headers=array(),$cookies=''){
        $curl=curl_init((string)$url);
        curl_setopt($curl,CURLOPT_HEADER,false);
        curl_setopt($curl, CURLOPT_FOLLOWLOCATION, true);
        curl_setopt($curl,CURLOPT_SSL_VERIFYPEER,false);
        curl_setopt($curl, CURLOPT_ENCODING, "");
        curl_setopt($curl,CURLOPT_RETURNTRANSFER,true);
        curl_setopt($curl,CURLOPT_HTTPHEADER,$headers);
        curl_setopt($curl, CURLOPT_COOKIE, $cookies);
        curl_setopt($curl,CURLOPT_TIMEOUT,20);
        $data = curl_exec($curl);
        // var_dump($data);
        curl_close($curl);
        return $data;
    }


