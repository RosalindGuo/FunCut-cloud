import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from app import ffmpeg_util
from app.audio_options import source_audio_mode
from app.stages import render


class SourceAudioTests(unittest.TestCase):
    def test_legacy_and_explicit_selection(self):
        for mode in ('plot', 'concat', 'beat', 'narration'):
            self.assertEqual(source_audio_mode({'mode': mode}), 'original' if mode in ('plot', 'concat') else 'none')
            for selected in ('original', 'vocals', 'none'):
                self.assertEqual(source_audio_mode({'mode': mode, 'source_audio': selected, 'keep_vocals': True}), selected)

    def test_real_render_all_modes_audio_and_bgm(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'work').mkdir(); (root/'output').mkdir()
            ffmpeg_util.run(['-f','lavfi','-i','color=c=blue:s=160x90:r=24:d=2',
                             '-f','lavfi','-i','sine=frequency=440:duration=2',
                             '-c:v','libx264','-pix_fmt','yuv420p','-c:a','aac','-shortest',str(root/'input.mp4')])
            for name, frequency in [('vocals',880),('narration',660),('bgm',220)]:
                ffmpeg_util.run(['-f','lavfi','-i',f'sine=frequency={frequency}:duration=2',str(root/f'{name}.wav')])
            source_levels = {}
            for mode in ('plot','concat','beat','narration'):
                for source in ('original','vocals','none'):
                    for bgm in (False,True):
                        with self.subTest(mode=mode,source=source,bgm=bgm):
                            plan={'mode':mode,'target':{'w':160,'h':90,'fps':24},'total_duration':2,
                                  'segments':[{'src':'input.mp4','start':0,'duration':2}],
                                  'bgm':'bgm.wav' if bgm else None,
                                  'narration_audio':'narration.wav' if mode=='narration' else None}
                            (root/'script.json').write_text(json.dumps(plan))
                            job={'options':{'mode':mode,'source_audio':source,'source_volume':1,'voice_volume':1,'bgm_volume':.6},
                                 'inputs':{},'media':[{'path':'input.mp4','has_audio':True}],
                                 'artifacts':{'script':'script.json','vocals':{'0':'vocals.wav'}},'stages':{'render':{}}}
                            with patch.object(render.jobstore,'save'):
                                render.run(job,root)
                            final=root/'output/final.mp4'
                            has_audio=ffmpeg_util.probe(final)['has_audio']
                            expected=source!='none' or bgm or mode=='narration'
                            self.assertEqual(has_audio,expected)
                            if not expected:continue
                            pcm=subprocess.check_output(['ffmpeg','-v','error','-i',str(final),'-vn','-ac','1','-ar','24000','-f','f32le','-'])
                            samples=np.frombuffer(pcm,dtype='<f4')[4800:36000]
                            def amplitude(freq):
                                t=np.arange(len(samples))/24000
                                return abs(np.sum(samples*np.exp(-2j*np.pi*freq*t)))*2/len(samples)
                            self.assertEqual(amplitude(440)>.005,source=='original')
                            self.assertEqual(amplitude(880)>.005,source=='vocals')
                            self.assertEqual(amplitude(660)>.005,mode=='narration')
                            self.assertEqual(amplitude(220)>.005,bgm)
                            if source != 'none':
                                frequency = 440 if source == 'original' else 880
                                if not bgm:
                                    source_levels[mode, source] = amplitude(frequency)
                                else:
                                    self.assertAlmostEqual(amplitude(frequency) / source_levels[mode, source], 1, delta=.03)
                                    job['options']['bgm_volume'] = 0
                                    with patch.object(render.jobstore, 'save'):
                                        render.run(job, root)
                                    pcm = subprocess.check_output(['ffmpeg','-v','error','-i',str(final),'-vn','-ac','1','-ar','24000','-f','f32le','-'])
                                    samples = np.frombuffer(pcm,dtype='<f4')[4800:36000]
                                    self.assertLess(amplitude(220), .005)
                                    self.assertAlmostEqual(amplitude(frequency) / source_levels[mode, source], 1, delta=.03)
                            if mode == 'plot' and source == 'original' and not bgm:
                                full_level = amplitude(440)
                                job['options']['source_volume'] = .5
                                with patch.object(render.jobstore, 'save'):
                                    render.run(job, root)
                                pcm = subprocess.check_output(['ffmpeg','-v','error','-i',str(final),'-vn','-ac','1','-ar','24000','-f','f32le','-'])
                                samples = np.frombuffer(pcm,dtype='<f4')[4800:36000]
                                self.assertAlmostEqual(amplitude(440) / full_level, .5, delta=.03)


if __name__=='__main__':unittest.main()
