import os
import sys
from flask import Flask, request, abort
from dotenv import load_dotenv


from linebot.v3 import (
    WebhookHandler
)
from linebot.v3.exceptions import (
    InvalidSignatureError
)
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    ReplyMessageRequest,
    TextMessage
)
from linebot.v3.webhooks import (
    MessageEvent,
    TextMessageContent
)

from google import genai
from google.genai import types
from google.cloud import firestore
from google.cloud import tasks_v2
import json

# Initialize Firestore DB (it automatically uses default DB and credentials in Cloud Run)
db = firestore.Client()
MAX_HISTORY_LENGTH = 20

# Cloud Tasks Configuration
task_client = tasks_v2.CloudTasksClient()
GOOGLE_CLOUD_PROJECT = os.environ.get('GOOGLE_CLOUD_PROJECT')
CLOUD_RUN_URL = os.environ.get('CLOUD_RUN_URL')
LOCATION_ID = 'us-central1'
QUEUE_ID = 'line-bot-tasks'

# Load environment variables
load_dotenv()

app = Flask(__name__)

# LINE Bot Configuration
CHANNEL_ACCESS_TOKEN = os.getenv('LINE_CHANNEL_ACCESS_TOKEN')
CHANNEL_SECRET = os.getenv('LINE_CHANNEL_SECRET')

if not CHANNEL_ACCESS_TOKEN or not CHANNEL_SECRET:
    print('Error: LINE_CHANNEL_ACCESS_TOKEN and LINE_CHANNEL_SECRET must be set in .env')
    sys.exit(1)

configuration = Configuration(access_token=CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(CHANNEL_SECRET)

# Gemini Configuration
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY')

if not GEMINI_API_KEY:
    print('Error: GEMINI_API_KEY must be set in .env')
    sys.exit(1)

client = genai.Client(api_key=GEMINI_API_KEY)

@app.route("/callback", methods=['POST'])
def callback():
    # get X-Line-Signature header value
    signature = request.headers['X-Line-Signature']

    # get request body as text
    body = request.get_data(as_text=True)
    app.logger.info("Request body: " + body)

    # handle webhook body
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        app.logger.info("Invalid signature. Please check your channel access token/channel secret.")
        abort(400)

    return 'OK'

@handler.add(MessageEvent, message=TextMessageContent)
def handle_message(event):
    user_id = event.source.user_id
    user_message = event.message.text
    reply_token = event.reply_token
    
    if not GOOGLE_CLOUD_PROJECT or not CLOUD_RUN_URL:
        app.logger.error("Missing GOOGLE_CLOUD_PROJECT or CLOUD_RUN_URL env variables.")
        return

    # 1. 準備 Payload
    payload = {
        "user_id": user_id,
        "user_message": user_message,
        "reply_token": reply_token
    }

    # 2. 建立 Cloud Task
    parent = task_client.queue_path(GOOGLE_CLOUD_PROJECT, LOCATION_ID, QUEUE_ID)
    task = {
        "http_request": {
            "http_method": tasks_v2.HttpMethod.POST,
            "url": f"{CLOUD_RUN_URL}/task/process_message",
            "headers": {"Content-type": "application/json"},
            "body": json.dumps(payload).encode()
        }
    }
    
    try:
        response = task_client.create_task(request={"parent": parent, "task": task})
        app.logger.info(f"Created task {response.name}")
    except Exception as e:
        app.logger.error(f"Failed to create task: {e}")


@app.route("/task/process_message", methods=['POST'])
def process_message_task():
    payload = request.get_json()
    if not payload:
        return 'No payload', 400
        
    user_id = payload.get('user_id')
    user_message = payload.get('user_message')
    reply_token = payload.get('reply_token')
    
    # Reference to user's chat history document in Firestore
    doc_ref = db.collection('user_chats').document(user_id)
    
    try:
        # Get existing history
        doc = doc_ref.get()
        if doc.exists:
            history = doc.to_dict().get('history', [])
        else:
            history = []
            
        # Build contents array from history
        contents = list(history)
            
        # Add current user message with system instruction
        current_msg = {
            "role": "user",
            "parts": [{"text": user_message + '\n\n<<請使用繁體中文回應>>'}]
        }
        contents.append(current_msg)

        # Generate response from Gemini
        response = client.models.generate_content(
            model='gemini-2.5-flash-lite', 
            contents=contents, 
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0),
                tools=[types.Tool(
                    google_search=types.GoogleSearch()
                )]
            )
        )
        reply_text = response.text
        
        if not reply_text:
            reply_text = "抱歉，系統無法產出內容（可能因為安全過濾或查無資訊）。"
        else:
            # Only save to history if successful
            history.append({"role": "user", "parts": [{"text": user_message}]}) # Save original user message without instruction
            history.append({"role": "model", "parts": [{"text": reply_text}]})
            
            # Truncate history if it exceeds max length (keep the most recent ones)
            if len(history) > MAX_HISTORY_LENGTH:
                # Keep an even number to ensure Q&A pairs are intact (always starting with 'user')
                history = history[-MAX_HISTORY_LENGTH:]
                
            # Save back to Firestore
            doc_ref.set({'history': history})

    except Exception as e:
        print(f"Error generating content from Gemini: {e}")
        reply_text = "Sorry, I encountered an error processing your request."

    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        line_bot_api.reply_message_with_http_info(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=[TextMessage(text=reply_text)]
            )
        )
        
    return 'OK', 200

@app.route("/")
def home():
    return "LINE Bot is running!", 200

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
