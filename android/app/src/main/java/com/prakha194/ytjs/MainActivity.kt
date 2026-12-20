package com.prakha194.ytjs

import android.annotation.SuppressLint
import android.app.Activity
import android.os.Bundle
import android.webkit.JavascriptInterface
import android.webkit.WebView
import android.webkit.WebViewClient
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/**
 * The whole app: a WebView for the UI and one bridge so the page can make network calls
 * from the phone instead of a server. A browser page cannot call YouTube directly (CORS);
 * a WebView with this bridge can, and the request leaves from the phone's IP.
 *
 * The page asks: native.fetch(url, method, headersJson, body) -> {"status":200,"body":"..."}
 * or {"error":"..."}. What it does with the answer is resolver.js.
 */
class MainActivity : Activity() {

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val web = WebView(this)
        web.settings.javaScriptEnabled = true
        web.settings.domStorageEnabled = true
        web.settings.allowFileAccess = true
        web.webViewClient = WebViewClient()
        web.addJavascriptInterface(Bridge(), "native")
        web.loadUrl("file:///android_asset/index.html")
        setContentView(web)
    }

    inner class Bridge {

        @JavascriptInterface
        fun fetch(url: String, method: String, headersJson: String, body: String?): String {
            return try {
                val conn = URL(url).openConnection() as HttpURLConnection
                conn.requestMethod = method.ifEmpty { "GET" }
                conn.connectTimeout = 15000
                conn.readTimeout = 30000
                conn.instanceFollowRedirects = true

                if (headersJson.isNotBlank()) {
                    val headers = JSONObject(headersJson)
                    for (key in headers.keys()) {
                        conn.setRequestProperty(key, headers.optString(key))
                    }
                }
                if (!body.isNullOrEmpty() && conn.requestMethod != "GET") {
                    conn.doOutput = true
                    conn.outputStream.use { it.write(body.toByteArray()) }
                }

                val code = conn.responseCode
                val stream = if (code in 200..299) conn.inputStream else conn.errorStream
                val text = stream?.bufferedReader()?.use { it.readText() } ?: ""
                JSONObject().put("status", code).put("body", text).toString()
            } catch (e: Exception) {
                JSONObject().put("error", e.message ?: "network").toString()
            }
        }
    }
}
