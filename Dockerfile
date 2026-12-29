FROM alpine:3.25 AS media
RUN apk add --no-cache build-base linux-headers xz
WORKDIR /src
RUN wget -qO source.tar.xz https://ffmpeg.org/releases/ffmpeg-7.1.3.tar.xz \
    && echo "f0bf043299db9e3caacb435a712fc541fbb07df613c4b893e8b77e67baf3adbe  source.tar.xz" | sha256sum -c - \
    && tar -xJf source.tar.xz --strip-components=1
RUN ./configure --disable-everything --disable-autodetect --disable-doc --disable-debug \
    --disable-x86asm --disable-ffplay --disable-ffprobe --disable-avdevice --disable-swscale \
    --enable-small --enable-protocol=pipe,tcp,udp,rtp --enable-demuxer=rtsp,rtp,sdp,concat,aac \
    --enable-muxer=flv,pcm_mulaw --enable-parser=h264,aac --enable-decoder=aac,h264 \
    --enable-encoder=pcm_mulaw --enable-filter=aresample,aformat,anull \
    --enable-bsf=aac_adtstoasc,h264_mp4toannexb,extract_extradata \
    && make -j6 ffmpeg

FROM alpine:3.25 AS runtime
RUN apk add --no-cache python3 py3-aiohttp openssl \
    && mkdir -m 700 /state && chown 10001:10001 /state
COPY --from=media /src/ffmpeg /usr/local/bin/ffmpeg
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
FROM runtime AS app
COPY main.py camera.py settings.py media.py events.py talkback.py THIRD_PARTY_LICENSE ./
ENTRYPOINT ["python3","main.py"]

FROM app AS tests
USER root
RUN apk add --no-cache ffmpeg
USER 10001:10001

FROM app AS bridge
