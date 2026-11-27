# Copyright (c) 2026 Nenad Micic
# SPDX-License-Identifier: Apache-2.0

"""FFmpeg graph for a channel-based 7.1.4 upmix of processed stereo PCM."""

# Keep the dry front pair and a shared centre anchor. The LFE stays silent.
# Bounded delays and band-limited copies add coverage on other speakers.
# The join labels follow WAVE channel-mask order. Some encoders use a
# different input track order and need an explicit channel remap.
# Spell out the channels for FFmpeg versions without the 7.1.4 alias.
FILTER = (
    "aresample=48000,aformat=channel_layouts=stereo,"
    "asplit=5[front][back][side][height_front][height_back];"
    "[front]pan=3.1|FL=0.65*FL|FR=0.65*FR|FC=0.24*FL+0.24*FR|LFE=0*FL[f];"
    "[back]pan=stereo|FL=0.10*FL-0.025*FR|FR=0.10*FR-0.025*FL,"
    "highpass=f=240,lowpass=f=4700,adelay=29|37[b];"
    "[side]pan=stereo|FL=0.14*FL-0.035*FR|FR=0.14*FR-0.035*FL,"
    "highpass=f=160,lowpass=f=6400,adelay=17|23[s];"
    "[height_front]pan=stereo|FL=0.065*FL|FR=0.065*FR,"
    "highpass=f=1200,lowpass=f=7400,adelay=13|19[tf];"
    "[height_back]pan=stereo|FL=0.045*FR|FR=0.045*FL,"
    "highpass=f=1500,lowpass=f=5900,adelay=41|47[tb];"
    "[f][b][s][tf][tb]join=inputs=5:"
    "channel_layout=FL+FR+FC+LFE+BL+BR+SL+SR+TFL+TFR+TBL+TBR:"
    "map=0.FL-FL|0.FR-FR|0.FC-FC|0.LFE-LFE|"
    "1.FL-BL|1.FR-BR|2.FL-SL|2.FR-SR|"
    "3.FL-TFL|3.FR-TFR|4.FL-TBL|4.FR-TBR"
)
