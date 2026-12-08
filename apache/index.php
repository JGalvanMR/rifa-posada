<?php
// Reenvía /rifa/index.php/... hacia el servicio local rifa-posada (puerto 8085).
// Se instala en /var/www/html/rifa/index.php; no requiere módulos de Apache adicionales.
$UPSTREAM = 'http://127.0.0.1:8085';
$BASE = '/rifa/index.php';

$path = isset($_SERVER['PATH_INFO']) ? $_SERVER['PATH_INFO'] : '';
if ($path === '') {
    header('Location: ' . $BASE . '/');
    exit;
}
if (!preg_match('#^/[A-Za-z0-9/._-]*$#', $path) || strpos($path, '..') !== false) {
    http_response_code(400);
    exit('Solicitud no válida');
}

$url = $UPSTREAM . $path;
$headers = "X-Rifa-Base: " . $BASE . "/\r\n" .
           "X-Forwarded-For: " . $_SERVER['REMOTE_ADDR'] . "\r\n" .
           "Connection: close\r\n";
if (!empty($_SERVER['CONTENT_TYPE'])) {
    $headers .= "Content-Type: " . $_SERVER['CONTENT_TYPE'] . "\r\n";
}
if (!empty($_SERVER['HTTP_COOKIE'])) {
    $headers .= "Cookie: " . $_SERVER['HTTP_COOKIE'] . "\r\n";
}

$ctx = stream_context_create(['http' => [
    'method' => $_SERVER['REQUEST_METHOD'],
    'header' => $headers,
    'content' => file_get_contents('php://input'),
    'ignore_errors' => true,
    'timeout' => 20,
]]);

$resp = @file_get_contents($url, false, $ctx);
if ($resp === false || !isset($http_response_header)) {
    http_response_code(502);
    exit('Servicio no disponible');
}

foreach ($http_response_header as $i => $h) {
    if ($i === 0) {
        if (preg_match('#^HTTP/\S+\s+(\d+)#', $h, $m)) {
            http_response_code((int)$m[1]);
        }
        continue;
    }
    $l = strtolower($h);
    foreach (['content-type:', 'set-cookie:', 'content-disposition:', 'cache-control:'] as $ok) {
        if (strpos($l, $ok) === 0) {
            header($h, false);
        }
    }
}
echo $resp;
