"""Authenticated slice and mask overlays for immutable stage artifacts."""
import io
import numpy as np
import nibabel as nib
from PIL import Image
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session
from app.core import storage
from app.core.security import require_roles, db_session
from app.models import AnalysisJob
from app.modules.imaging.windowing import ct_window_grayscale
from .image_inputs import result_display_intensity

router=APIRouter(tags=['分析结果预览'])
clinical=require_roles('doctor','admin')


def views(db,job_id):
    job=db.get(AnalysisJob,job_id)
    if job is None or job.status!='succeeded' or not job.output_path:
        raise HTTPException(404,'分析结果尚不可查看')
    result=job.result
    values=result.get('alignment') if result.get('phase') in ('alignment','prediction') else [result['segmentation']] if 'segmentation' in result else []
    return job,{v['kind']:v for v in values or []}


def path_for(job,relative):
    root=storage.absolute_path(job.volume_id,job.output_path)
    path=(root/relative).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise HTTPException(404,'产物不存在')
    return path


@router.get('/analysis-jobs/{job_id}/views')
def list_views(job_id:int,user=Depends(clinical),db:Session=Depends(db_session)):
    job,items=views(db,job_id)
    return {'items':[{'kind':kind,'slices':nib.load(path_for(job,v['image'])).shape[2],
        'labels':{'wg':'完整前列腺','pz':'外周带','tz':'移行带'}} for kind,v in items.items()]}


@router.get('/analysis-jobs/{job_id}/views/{kind}/{index}')
def slice_view(job_id:int,kind:str,index:int,opacity:float=Query(.4,ge=0,le=1),zones:str=Query('wg,pz,tz',max_length=20),
    user=Depends(clinical),db:Session=Depends(db_session)):
    job,items=views(db,job_id)
    if kind not in items: raise HTTPException(404,'模态不存在')
    selected=[z for z in zones.split(',') if z]
    if set(selected)-{'wg','pz','tz'}: raise HTTPException(422,'未知分区')
    item=items[kind];image=nib.load(path_for(job,item['image']))
    if not 0<=index<image.shape[2]: raise HTTPException(422,'切片超出范围')
    def plane(volume):
        selected=volume.dataobj[:,:,index] if volume.ndim==3 else volume.dataobj[:,:,index,0]
        return np.asarray(selected).T
    pixels=plane(image).astype(float)
    if kind == 'ct':
        gray = ct_window_grayscale(pixels, result_display_intensity(job, item))
    else:
        finite=pixels[np.isfinite(pixels)]
        low,high=np.percentile(finite,[1,99]) if finite.size else (0,1)
        gray=np.clip((np.nan_to_num(pixels)-low)/max(high-low,1e-8),0,1)*255
    rgb=np.repeat(gray[:,:,None],3,axis=2)
    colors={'wg':(65,185,240),'pz':(75,215,135),'tz':(255,175,65)}
    for zone in selected:
        volume=nib.load(path_for(job,item['masks'][zone]))
        if volume.shape != image.shape[:3] or not np.allclose(volume.affine,image.affine,atol=1e-4,rtol=0):
            raise HTTPException(409,'标注与影像网格不一致')
        mask=plane(volume)>0
        rgb[mask]=(1-opacity)*rgb[mask]+opacity*np.array(colors[zone])
    output=Image.fromarray(rgb.astype('uint8'))
    spacing=image.header.get_zooms();width,height=output.size
    display_height=max(1,round(height*spacing[1]/spacing[0]))
    output=output.resize((width,display_height));output.thumbnail((900,900))
    stream=io.BytesIO();output.save(stream,format='PNG')
    return Response(stream.getvalue(),media_type='image/png')
