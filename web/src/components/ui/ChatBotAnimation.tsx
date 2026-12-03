import { DotLottieReact } from "@lottiefiles/dotlottie-react";

const CHAT_BOT_LOTTIE_URL = "/chat-bot.lottie";

export function ChatBotAnimation({
  width = 240,
  height = 147,
  speed = 0.8,
  className,
}: {
  width?: number;
  height?: number;
  speed?: number;
  className?: string;
}) {
  return (
    <div
      className={`chat-bot-animation-wrapper${className ? ` ${className}` : ""}`}
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        width: "100%",
        lineHeight: 0,
        pointerEvents: "auto",
        userSelect: "none",
      }}
      title="Pegasus AI Assistant 🤖"
    >
      <div
        style={{
          width,
          height,
          maxWidth: "100%",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <DotLottieReact
          src={CHAT_BOT_LOTTIE_URL}
          speed={speed}
          autoplay
          loop
          style={{ width: "100%", height: "100%", display: "block" }}
        />
      </div>
    </div>
  );
}
