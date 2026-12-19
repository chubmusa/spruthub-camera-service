/*
 * Camera Telegram — глобальный сценарий Sprut.hub.
 *
 * 1. Вставьте свои bot token и chat ID ниже. Не публикуйте заполненный файл.
 * 2. Camera Service должен быть установлен на том же Raspberry Pi.
 * 3. Сохраните сценарий и нажмите «Выполнить» (Play).
 *
 * Текст и фото отправляет Sprut.hub напрямую через Telegram Bot API.
 * Видео ставится в фоновую задачу Camera Service и отправляется им в Telegram.
 */

var token = "PASTE_TELEGRAM_BOT_TOKEN_HERE";
var chatIDs = ["PASTE_TELEGRAM_CHAT_ID_HERE"];
var cameraService = "http://127.0.0.1:8899";

global.cameraVideoLocks = global.cameraVideoLocks || {};

function cameraTelegramSafeError(error) {
    var message = error && error.message ? String(error.message) : String(error);
    if (token && token !== "PASTE_TELEGRAM_BOT_TOKEN_HERE") {
        message = message.split(token).join("[BOT_TOKEN_HIDDEN]");
    }
    return message;
}

// Текстовое сообщение.
global.cameraTelegramText = function(message, options) {
    try {
        options = options || {};
        var targets = options.chatId ? [String(options.chatId)] : chatIDs;
        targets.forEach(function(chatID) {
            var request = HttpClient.POST("https://api.telegram.org")
                .path("bot" + token)
                .path("sendMessage")
                .queryString("chat_id", chatID)
                .queryString("text", String(message == null ? "" : message))
                .queryString("parse_mode", "HTML");
            if (options.notify != null) {
                request.queryString("disable_notification", String(!options.notify));
            }
            if (options.topic && String(chatID).indexOf("-") === 0) {
                request.queryString("message_thread_id", String(options.topic));
            }
            var response = request.send();
            log.info("Camera Telegram: текст отправлен в chat_id " + chatID);
        });
    } catch (e) {
        log.error("Camera Telegram: ошибка отправки текста: " + cameraTelegramSafeError(e));
    }
};

// Фото с камеры. Возвращаемый JPEG передаётся multipart-запросом в Telegram.
global.sendCameraPhotoToTelegram = function(options, positionalCaption) {
    try {
        // Совместимость с обоими форматами:
        // sendCameraPhotoToTelegram(1, "Подпись")
        // sendCameraPhotoToTelegram({ camera_id: "1", caption: "Подпись" })
        if (options == null || typeof options !== "object" || Array.isArray(options)) {
            options = {
                camera_id: options == null ? "1" : options,
                caption: positionalCaption
            };
        }
        options = options || {};
        var cameraId = String(options.camera_id || options.camera || "1");
        var url = cameraService + "/api/camera/" + encodeURIComponent(cameraId) + "/photo";
        var photo = HttpClient.GET(url).send().getBinary();
        if (!photo) {
            throw new Error("Camera Service не вернул JPEG для камеры " + cameraId);
        }

        var targets = options.chatId ? [String(options.chatId)] : chatIDs;
        targets.forEach(function(chatID) {
            var request = HttpClient.POST("https://api.telegram.org")
                .path("bot" + token)
                .path("sendPhoto")
                .queryString("chat_id", chatID)
                .queryString("caption", options.caption || ("📸 Камера " + cameraId));
            if (options.notify != null) {
                request.queryString("disable_notification", String(!options.notify));
            }
            if (options.topic && String(chatID).indexOf("-") === 0) {
                request.queryString("message_thread_id", String(options.topic));
            }
            request.fieldMultipart("photo", photo, "camera_" + cameraId + ".jpg", "image/jpeg").send();
            log.info("Camera Telegram: фото камеры " + cameraId + " отправлено");
        });
    } catch (e) {
        log.error("Camera Telegram: ошибка отправки фото: " + cameraTelegramSafeError(e));
    }
};

// Видео: запрос немедленно возвращает HTTP 202, отправка идёт в фоне на Camera Service.
global.sendCameraVideoToTelegram = function(options, positionalDuration, positionalCaption) {
    try {
        // Совместимость с обоими форматами:
        // sendCameraVideoToTelegram(1, 15, "Подпись")
        // sendCameraVideoToTelegram({ camera_id: "1", duration: 15, caption: "Подпись" })
        if (options == null || typeof options !== "object" || Array.isArray(options)) {
            options = {
                camera_id: options == null ? "1" : options,
                duration: positionalDuration,
                caption: positionalCaption
            };
        }
        options = options || {};
        var cameraId = String(options.camera_id || options.camera || "1");
        var duration = Number(options.duration || 10);
        if (duration < 3 || duration > 60) {
            throw new Error("Длительность видео должна быть от 3 до 60 секунд");
        }

        var cooldown = Number(options.cooldown == null ? 15 : options.cooldown);
        var now = Date.now();
        var last = global.cameraVideoLocks[cameraId] || 0;
        if (cooldown > 0 && now - last < cooldown * 1000) {
            log.info("Camera Telegram: видео камеры " + cameraId + " пропущено — действует антидребезг");
            return;
        }
        global.cameraVideoLocks[cameraId] = now;

        var payload = {
            camera_id: cameraId,
            duration: duration,
            caption: options.caption || ("🎥 Камера " + cameraId)
        };
        var response = HttpClient.POST(cameraService)
            .path("api/telegram/video")
            .header("Content-Type", "application/json")
            .body(payload)
            .send();
        log.info("Camera Telegram: запрос видео передан в Camera Service: " + response);
    } catch (e) {
        log.error("Camera Telegram: ошибка запуска видео: " + cameraTelegramSafeError(e));
    }
};

// Тесты для запуска вручную из редактора глобального сценария.
global.cameraTelegramTest = function() {
    global.cameraTelegramText("Camera Telegram подключён. Sprut.hub работает!");
};

global.cameraTelegramPhotoTest = function(cameraId) {
    global.sendCameraPhotoToTelegram({
        camera_id: String(cameraId || "1"),
        caption: "Тест фото с камеры " + String(cameraId || "1"),
        notify: true
    });
};

global.cameraTelegramVideoTest = function(cameraId) {
    global.sendCameraVideoToTelegram({
        camera_id: String(cameraId || "1"),
        duration: 10,
        caption: "Тест видео с камеры " + String(cameraId || "1"),
        cooldown: 15
    });
};

global.cameraTelegramDebug = function() {
    global.cameraTelegramText("Проверка Telegram API из Sprut.hub");
};

log.info("Camera Telegram: глобальные функции загружены");
