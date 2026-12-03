import { DotLottieReact } from "@lottiefiles/dotlottie-react";

const CAT_LOTTIE_URL = "/cat.lottie";

export function CatAnimation({
  width = 210,
  height = 150,
  speed = 0.6,
  className,
}: {
  width?: number;
  height?: number;
  speed?: number;
  className?: string;
}) {
  return (
    <div
      className={`cat-animation-wrapper${className ? ` ${className}` : ""}`}
      style={{
        display: "inline-flex",
        alignItems: "flex-end",
        justifyContent: "center",
        pointerEvents: "auto",
        lineHeight: 0,
        height: 40,
        position: "relative",
        // Compensate for transparent padding in lottie canvas so cat sits snugly near Prompt tab
        marginLeft: -56,
        marginRight: -40,
        marginBottom: -1,
      }}
      title="Meow! 🐱"
    >
      <div
        style={{
          width,
          height,
          flexShrink: 0,
          transform: "translateY(28px)",
          lineHeight: 0,
          pointerEvents: "none",
        }}
      >
        <DotLottieReact
          src={CAT_LOTTIE_URL}
          speed={speed}
          autoplay
          loop
          style={{ width: "100%", height: "100%", display: "block" }}
        />
      </div>
    </div>
  );
}
